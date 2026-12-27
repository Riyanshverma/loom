# Security

Loom separates tenants by columns: every row carries the identity tuple, and every read
filters on it. The transports authenticate and set the request's `AuthInfo`; the shared
gate and the handlers authorize; nothing downstream reads a raw credential. To report a
vulnerability, and for the deployment hardening checklist, see
[SECURITY.md](../../SECURITY.md).

HTTP and MCP pass the authorized target to the handler. An omitted optional
namespace takes that target; a read-only operation also takes its omitted
optional organization, including a code read authorized by its verified token.
Writes keep their validated organization for stable idempotency hashes across
builds. Explicit identities and required fields remain unchanged; a code read
never takes the caller's memory namespace. A `"-"`, empty or blank namespace is an
omitted one on both transports (`gates.with_resolved_org`, before validation): the
gate checks the caller's role across the org for a call that names no namespace, so
the handler must not run on that literal namespace, which no claim or grant names.
An operation that requires a namespace answers `VALIDATION_FAILED` naming it; one where
it is optional runs without it, except a `code.*` op, which takes the code namespace.

## Threat model

| Threat                                                                | Boundary                                                                                                                                                                                                                                                                                                                                                                                                 | Enforced by                                                                                                                       |
| --------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| An unauthenticated caller reads or writes data                        | Bearer token on every op; 401 before the body is read                                                                                                                                                                                                                                                                                                                                                    | `server/transport/http.py` (`_extract_auth`), `server/auth/jwt.py`                                                                |
| A forged or tampered token                                            | Signature, algorithm allow-list, `kid`, issuer, audience, time claims                                                                                                                                                                                                                                                                                                                                    | `server/auth/jwt.py` (`verify_token`)                                                                                             |
| A revoked token keeps working                                         | Per-process revocation snapshot, fail closed until loaded                                                                                                                                                                                                                                                                                                                                                | `server/auth/revocation.py`                                                                                                       |
| Tenant A reads tenant B's rows                                        | Org + namespace check on every call; row-scoped ops check the row's scope                                                                                                                                                                                                                                                                                                                                | `server/auth/authz.py` (`check_authorized`, `row_reach`, `row_in_scope`)                                                          |
| A refusal confirms that an id or namespace exists                     | An answer as for a missing row, or a generic "cannot access", never a 403 naming another tenant's target                                                                                                                                                                                                                                                                                                 | Row-scoped handlers; the restricted gate                                                                                          |
| One caller exhausts shared capacity                                   | Token buckets per namespace, org and actor                                                                                                                                                                                                                                                                                                                                                               | `server/core/ratelimit.py`                                                                                                        |
| An agent is induced to echo or enumerate memory                       | `read_scope` ceilings, exposure ledger, breadth budgets, prompt fencing                                                                                                                                                                                                                                                                                                                                  | `server/identity/domain/read_scope.py`, `server/identity/app/policy_gate.py`, `server/memory/domain/prompt_fence.py`              |
| Stored text carries instructions into a later prompt                  | Recalled memory is fenced with a per-prompt nonce                                                                                                                                                                                                                                                                                                                                                        | `server/memory/domain/prompt_fence.py`                                                                                            |
| Secrets written as memory are embedded and served                     | Sensitivity detection; `high` rows, and chunks, digests and turns that read as high, are never embedded                                                                                                                                                                                                                                                                                                  | `server/memory/domain/sensitivity.py`, `sensitivity_sweep` worker                                                                 |
| Audit rows are edited or deleted                                      | Per-row hashes plus a hash-chained checkpoint per window                                                                                                                                                                                                                                                                                                                                                 | `server/observability/audit.py`, `audit_verifier` worker                                                                          |
| Erasure leaves residue                                                | Checkpointed saga ending in a residue census                                                                                                                                                                                                                                                                                                                                                             | `server/erasure/app/saga.py`, `server/erasure/store/census.py`                                                                    |
| A service signs beyond its end users                                  | A platform issuer signs for its listed orgs alone, no two for one org, and an org's own issuer for that org alone; a token names one user and agent, never a group or a role                                                                                                                                                                                                                             | `server/auth/jwt.py` (`_verify_end_user`), `server/settings/catalog.py` (`EndUserIssuer`)                                         |
| A collection is read without a grant                                  | Only grants of the request's principals, inherited down the tree, open one                                                                                                                                                                                                                                                                                                                               | `server/auth/sharing.py`, `server/auth/authz.py` (`check_authorized`)                                                             |
| A hostile document takes over a parser                                | Parsing runs in the extractor service, never the server: each extraction in a child with no token, no environment, no socket (seccomp) while extractions run one at a time (the default), no new process and bounded memory and CPU; the server checks what it returns as untrusted                                                                                                                      | `extractor/loom_extractor/child.py`, `server/knowledge/domain/extract/validate.py`, [document extraction](document-extraction.md) |
| A hostile repository file stalls a code parser or exhausts its memory | Every tree-sitter parse runs first in a child process (resource limits, not a sandbox) under `code_parse_timeout_s` and `code_parse_memory_mb`, and is parsed in the server, one parse at a time and off the event loop, only when it finished there within both; a PR overlay starts no overlay job later than one parse deadline past its window. The bounds and their overhead are in `bounded_parse` | `server/code/domain/extract/bounded_parse.py`, `server/code/domain/extract/parse_child.py`, `server/code/app/index/pr_overlay.py` |
| A hostile chat export exhausts a server process                       | A workspace export's ZIP is opened in the server with the standard library alone, one step at a time per process, off the event loop: part sizes, the end records and the directory are checked before `zipfile` reads it, each member's size and inflation ratio before it is read; inflation stops at the declared size and checks the CRC, and a member's JSON values are counted before it is parsed | `server/knowledge/app/archive_parts.py`, [document extraction](document-extraction.md#the-service-boundary)                       |

Out of scope: an attacker who already operates the ClickHouse database, vulnerabilities
in ClickHouse or the integrated backends, and third-party MCP clients.

## Tokens

Credentials are JWTs. `loom mint-token`, the dashboard, self-signup, OIDC login, the
OAuth server and a gateway all produce the same claim shape. Minting and the claim table
are in [tokens and grants](../guides/tokens-and-grants.md).

**Verification** (`verify_token` in `server/auth/jwt.py`):

- Algorithms are an allow-list: `HS256` and `RS256`. `alg=none` and every other
  algorithm are refused.
- The key is picked by the header's `kid` and `alg` (`server/auth/keyring.py`): a key in
  `loom.signing_keys`, the root secret (kid `default`, HS256), or a gateway's RS256 public
  key in `LOOM_JWT_PUBLIC_KEYS_JSON`. A missing `kid` means `default`; an RS256 token of
  `default` verifies with a PEM RSA root secret (which signs as `default`) and with the
  gateway map's `default`. A `kid` with no key under the token's algorithm is refused,
  and so is a retired one, unless the gateway map still lists it with a key this
  deployment never retired: a retire stops Loom's keys under every kid, and a gateway
  kid verifies until it leaves the map.
- `iss` must be `LOOM_JWT_ISSUER` or in `LOOM_JWT_TRUSTED_ISSUERS`; `aud` must be
  `LOOM_JWT_AUDIENCE`. `iat`, `sub`, `iss` and `aud` are required. `exp` is enforced when
  present, with `LOOM_JWT_LEEWAY_SECONDS` (30) of skew.
- A Loom claim of the wrong shape (non-string `org`, non-list `namespaces`, unknown role)
  refuses the token, and so do a `sub` that is empty or blank or starts or ends with
  whitespace, and an `ns_roles` that is neither left out nor null and is not an object
  with at least one entry.
- `verify_bearer` (`server/auth/bearer.py`) parses the bearer for routes outside the
  operation transport: 401 `AUTH_INVALID` for a missing, foreign-scheme or failing token;
  503 `AUTH_UNAVAILABLE` with `Retry-After` while revocation or the keyring is not loaded.

**Signed artifacts.** A bot's consent link and the authorization code an approval answers
(`server/auth/consent.py`) are JWTs the keyring signs (`jwt.sign_artifact`) for audiences
of their own, `<LOOM_JWT_AUDIENCE>#delegation-link` and `<LOOM_JWT_AUDIENCE>#delegation-code`.
Neither is ever `LOOM_JWT_AUDIENCE`, so `verify_token` refuses both: a link or a code is
data the server hands out and reads back, and a bot or a browser that holds one must not
call an op with it. `jwt.open_artifact` reads one back under the same key choice, issuer
check and expiry as a token, for its own audience alone, so a code never opens as a link,
and refuses while the keyring is not loaded or is stale. A link carries a nonce that its
first answer, Approve or Deny, spends in the OAuth store (`use_once`), so a link answers
once; a code lasts 60 seconds. Approve checks that a code can be signed before it spends
the nonce.

**The consent page.** `/oauth/delegate`, the page a consent link opens
(`server/auth/delegation_page.py`), is a sign-in surface of its own. With an org connection
on the org's host, or `oauth_login_provider: oidc`, it starts a round trip of its own kind,
`delegation`, that names the link's org; otherwise its password form signs in to that org
alone. Either way the sign-in passes the checks every sign-in does (the org host's org, the
SCIM refusal, an account whose login handle no token carries), keeps no identity provider
token and mints no Loom token. Each of its routes, and the identity provider's callback,
checks that this cell holds the link's org and that the org is active before it reads an
account or records anything (`tenancy.ensure_held` with no principal, so nothing is
placed), as the op gate checks it for `delegation.grant`. A link names the org of a bot
this cell holds, but the token endpoint signs links too (a `delegation_required` answer's
link, a renewal link) with no cell check, so for a bot of a suspended org this is the
check that refuses. A link of an org that is suspended, has no registry row or is held
elsewhere signs no one in and records nothing. The page then refuses a person revoked
outright or by a cutoff after the sign-in, and refuses while the revocation list is not
loaded. Its Approve records nothing through an org connection that no longer serves at the
version the sign-in started at, as a connect approval mints nothing then.

**Mirrored reader identity.** `server/auth/reader_identity.py` selects the person a
credential may read document permission lists as. A primary sign-in token with `sid`
and no `creator` reads as its own subject. A delegated token reads as its creator only
with the signed Boolean `reads_as_creator` claim. Missing means false; a non-Boolean
claim refuses the token. An on-behalf request, an end-user identity and auth-off mode
name nobody. A subject spelling proves neither a verified email nor a hosted domain.
A registered bot's own token reads as no person, but through the `reads_as` mappings of
the labels its row declares (`bot_name`); of the tokens made from another, only an
assistant answer token whose creator is its own subject and that carries the signed
Boolean `reads_as_bot` claim does, which the assistant sets only when it answers the
bot's own token.

`POST /v1/me/personal_tokens.create` sets this claim only from a person's primary
first-party sign-in session. It rejects service accounts, delegated tokens,
third-party sessions and on-behalf headers before saving anything. Its grant ceilings,
restricted grants, expiry and revocation follow the service-account mint; its saved
row has `kind=personal_agent`. Row kind grants no access. The general
`service_accounts.create` route ignores any body-supplied reader claim. Ordinary
delegation never copies it. The assistant sets it explicitly for one answer only when
its caller names the same person as the delegated creator; an answer's child loses it.
Mirrored source registration remains unavailable while the document-access and session
protections are incomplete ([document sources](document-sources.md#who-may-read)).

A personal token reads by default what its creator reads, save what only their sign-in
session reads (below), and the person narrows it. With no namespaces named, or with `*`
among them, its claim covers `*` at the role of the sign-in that minted it, as any
delegated `*` token's is: `writer` for a person who administers no org, `admin` for an
org or platform admin. The gate's creator cap (`_check_delegated`) holds it to the
creator's live grant in each namespace on every request, so it reads and writes where
the creator does, and covers a namespace the creator gains later. A person who
administers no org gets a token that administers a namespace only where they name that
namespace at `admin` at mint, so a default token of theirs that leaks, or that a prompt
injection steers, grants, deletes and erases nothing; an org admin's default token
administers where they hold an admin grant, unless they name a narrower list. A listing
counts a delegated token's flat `admin` only where its creator holds an admin grant in
the org (`authz.lists_as_flat_admin`), `grants.pending_for_me` lists a request only
where the gate admits the token as the namespace's admin, never on its subject's admin
grant alone, and memory search caps a delegated token's `top_k` at the lower of its role
and its creator's grant. A named list keeps the roles
asked for, each capped by the creator's grant at mint and on every request. A restricted
namespace still needs the token's own grant there, which the mint caps at `writer`
(`viewer` on a repository) and the restricted gate's two factors check, and a collection
still needs its name in the claim (a child token reaches a collection as far as its
creator does, below), so what an admin restricted stays restricted. A Standard token
takes the same roles.

The same token reads the person's connected accounts live, and the live sources that read
upstream as a person, as that person, through the signed Boolean `live_accounts` claim
([live broker](live-broker.md#whom-a-leg-runs-as)). The mint sets it unless the body
sends `live_accounts: false`, and refuses a value that is not a Boolean. Missing means
false; a non-Boolean claim refuses the token, and a token carries it only with
`reads_as_creator` (`jwt.mint_token` refuses the pair otherwise).
`reader_identity.live_accounts_subject` names the creator only for a token with both
claims, made from another token, of one org, with an issue time and acting for no one.
`service_accounts.create` ignores it from a body, ordinary delegation never copies it,
and the assistant's answer token keeps it only where it keeps `reads_as_creator`, from a
caller that carries it. The connected account's checks run as they run for the person's
session (`connected_accounts.reading_subject`): the creator's standing, a disconnected or
replaced account, and the token's revocation each refuse. Every other act a person takes
as the owner of an account or a source needs their own sign-in session
(`connected_accounts.own_subject`): connecting an account; adding a connected source,
changing its items and probing it; reading their MCP worker sources live and their
copies; and seeing the owner's details of their sources in `knowledge.source.list` and
`knowledge.source.inspect`. `connected_sources.require_operator`
(`server/knowledge/app/connected_sources.py`) admits the owner's session, while the owner
still writes in the namespace, or a token that administers the namespace, whoever owns
the source, to: pause and resume an MCP worker source (`sources._set_paused`) and refresh
it (`sources._request_worker_refresh`), sync a connected source
(`sources._require_syncable`), change the exclusion list of either
(`source_exclusions.handle_knowledge_source_exclude`, through `sources.require_manager`)
and remove either (`sources.require_manager`), all under `server/knowledge/app/`.
Setting a connected source's `rate_budget` always needs the owner's session
(`sources._require_rate_owner`, through `sources._Caller.owner`), from an owner who also
administers the namespace.

The same rule names the person behind a credential for raw sessions
(`server/auth/own_namespace.py`, `person_behind`): a sign-in, a personal token, or a root
token that is not a service account and acts for nobody else (`loom mint-token --subject
<email> --user-token`). A general service-account token (a Standard or capture dashboard
token, `loom mint-token` without `--user-token`), an admin-minted token and every child
token name nobody, so each is its own writer ([session reach](#session-reach)).

**Signing keys.** `LOOM_JWT_SECRET` is the root secret: it signs as kid `default` and
seals the private half of every other key in `loom.signing_keys`, so a database reader
without it cannot mint tokens. Every process loads the keyring at boot and every
`LOOM_JWT_KEYRING_REFRESH_SECONDS` (30 s); the newest active key signs, else the root
secret (HS256, or RS256 for a PEM RSA one; any other PEM signs nothing and sign-ins answer
503 `NO_SIGNING_KEY`). A keyring last read longer ago than
`LOOM_JWT_REVOCATION_MAX_STALE_SECONDS` (at least three refresh intervals) verifies
nothing (503 `AUTH_UNAVAILABLE`) and signs nothing (503 `BACKEND_UNAVAILABLE`) until a read
lands: a retire since may be unseen. The public keys of RS256 keys are served at
`GET /v1/.well-known/jwks.json`. With `LOOM_INFERENCE_TOKEN_AUDIENCE` the newest RS256 key
also signs the identity token Loom exchanges at an inference gateway; that gateway trusts
those keys, so Loom refuses the settings when the token's audience is `LOOM_JWT_AUDIENCE` or
its issuer one Loom's verifier accepts, and a retire may not leave no RS256 key active. The `default` row holds `HMAC(root, label)`, written by
the workers leader or a keyring command (never a replica's first boot, which would trust a
mistyped secret); a process whose root does not match it reports
`keyring_root_mismatch`, and the keyring commands and `loom mint-token` refuse there.

**Outbound requests.** A server-side sender that Loom's own code builds sends its credential
and its body only to the address it was given. Of the senders that hold either, only the shared
provider and source clients (`server/clients/_http.py`) follow a redirect, and only one
whose target has the scheme, host and port of the request it answers. Such a redirect is
followed with the request's headers: a 307 or a 308 keeps the method and the body, and a
POST answered a 301, a 302 or a 303 is sent again as a GET without the body. One read asks
the address a redirect names: a transcript's download link that
answers a redirect to another of the store's hosts is read there once, without the token.
Any other address that answers a redirect to another scheme, host or port fails as any
status that is no success does; where it is a setting or a repository entry's remote,
configure the address it redirects to. The cloud credential refresh follows no redirect:
one fails the refresh as a credential service that cannot be reached does. A client of
another ClickHouse (a tracker host, a query-history source, a live source, a record
database, an absorb's source, the ClickHouse servers a deployment move copies between)
follows none either: `server/core/remote_ch.py` builds each one, a redirect fails the
statement as any status that is no success does, and a plain connection to a vetted
address goes through no proxy the environment names. The commands a move runs on its
target (`loom ch-setup`, `loom migrate`, `loom authority switch`) open it as their own
deployment's ClickHouse. The rule does not cover the download of pinned model files, which
holds no credential and checks each file by hash, or the senders inside libraries, such as
the object store and the database driver's clients of the deployment's own ClickHouse.
`tests/unit/test_server_senders_follow_no_redirect.py` reads the server with its client
commands, the extractor and the source worker for a sender that asks otherwise.

**Model calls behind the gateway.** While the gateway is required
(`LOOM_INFERENCE_GATEWAY_REQUIRED`, a token exchange, or the workload token sent as the
bearer), model calls and the memory
content posted to classifiers and rerankers go only to the hosts
`LOOM_INFERENCE_GATEWAY_HOSTS` lists, matched exactly (`Settings.off_gateway`); an
allow-list, so a cloud's own endpoint, an IP address or a look-alike name is refused as a
provider's API is. The settings refuse to load with no hosts, or with an API root, the
token endpoint or a rerank endpoint elsewhere, or the Gemini embedder (`gateway_refusal`),
and with a `builtin:cohere` code-search or knowledge-search default
(`_check_rerank_defaults`). `builtin:local` scores candidates in the server process and
sends no content: it is allowed, and only its pinned model files are fetched.
Model calls go through their own client, `server/clients/_http.py::get_model_client`,
whose request hook (`_on_request`) checks every request the client sends and refuses
every other host, and a redirect to another host is never followed; GitHub and an issuer's
discovery document use the other client, which has no such hook. The rerank and classify
senders, on their own clients, check each URL. Every
check reads the host as httpx sends it (`url_host`: httpx's parser, an IDN as punycode),
so a URL with several `@` or a backslash cannot pass the check for one host and be sent to
another. `namespace.register` refuses a `classify_endpoint` that is not https at the
default port of a listed host (422), and one stored before is never called: a namespace
admin can neither send memory content off the gateway nor reach another port or service
with it. A dashboard configuration goes through the same check: refused at save (422), and
a stored one that fails is not applied, its serving vector settings included
(`provider_runtime.load_active_configuration`), and `/v1/health` reports
`model_configuration_refused`. The check reads only the embedding, so a refused one always
differs from the one in force and the vector tables may hold that other space; it fails
closed: every data-plane request on that server answers 503 `GATEWAY_REQUIRED` with no
`Retry-After` (the gate's `refusal`, which the maintenance middleware reads) and readiness
fails, until a configuration the check accepts, or a reset to the environment, replaces
it; the transition that replaces it takes the hold over. A rolling restart stops at such a
server until then. A refusal (`GATEWAY_REQUIRED`) is a setting to fix, and neither SDK
retries it.

**Rotation.** `loom signing-key rotate [--algorithm HS256|RS256] [--activate-in 300]`
writes a key whose `activate_at` lies `--activate-in` seconds ahead on the clock of the
store that holds the keyring (Postgres under the Postgres authority, else the ClickHouse
server); it must exceed two of the slowest process's refresh intervals (each process records
its own in `loom.keyring_readers` hourly), so every process verifies the key before any
token carries it. A process judges `activate_at` on the store's time at its last read,
counted on by a clock that a step of its host's wall clock does not move. Until a process
has read the keyring once, it refuses tokens with a retryable 503 and signs none. Tokens
signed under an older `kid` verify until `loom signing-key retire <kid>`, which invalidates
them all within a refresh interval.
`default` can be retired too, for an RS256-only deployment; a retire that would leave no
key to sign with is refused. One retire runs at a time across the deployment (a cluster
claim, `server.core.leases.holding`), and it reads the keyring with sequential consistency
(from Postgres under the Postgres authority), so two retires at once cannot each leave the
other's key as the last signer. Changing `LOOM_JWT_SECRET` re-keys everything: keyring keys
and stored credentials sealed with the old value no longer open.

**Expiry.** Tokens have no `exp` unless minted with a TTL (`--ttl-days`). Every token
Loom mints carries a `jti`; an outside token without one is identified by its digest.

**Revocation** (`server/auth/revocation.py`). `loom.revoked_tokens` holds revoked `jti` or
`sub` values, optionally with an issued-before cutoff. An end user's tokens are revoked by
subject under their org, `<org>/user:<id>`
(`server.core.principals.end_user_revocation_subject`), since `user:<id>` names one person
per org. Each process loads a snapshot at boot and refreshes it on its own loop every
`LOOM_JWT_REVOCATION_CACHE_TTL_SECONDS` (30 s). Under the Postgres authority a refresh reads
only the revocations written since the last one: each write takes the next value of the one
`loom.revocation_seq` row, locked to its commit, so the seqs have no gaps and commit in
order, and the refresh reads past the last seq it applied, from the oldest of the rows it
keeps: the last row it read of each of the last few keys. A row it finds at a seq it read
must be the one it read there, at least one kept row must still be there, and one no longer
there must have been swept (ten days past its expiry, an owed revocation at its expiry) or
have its key written again since. A write stores an expiry already past as its own time, so
no row counts as swept before it is ten days old. When the counter fell back or a check
fails (a failover lost commits and new writes took their seqs), it reads every revocation
again, as it does at boot and every `LOOM_JWT_REVOCATION_FULL_READ_SECONDS` (an hour). A
full read keeps the revocations the process writes while it runs.

A subject name is an org's, as `user:<id>` is: a subject's revocation and its cutoff name
the org they hold in (`revocation.subject_key`), so the same name's account in another org
keeps working, and a token is refused by the revocations in its own org of its subject and
of the subjects it was made from. A token of no one org (`*`) is refused by its subject's
revocation in any org. The key holds the org with its `%` and `/` percent-encoded, so an org
name from before the DNS-label rule gets a revocation of its own too. Two kinds of row still
hold in every org: an `sa:` subject's, since a bot's name is unique in the deployment, and
one written before revocations named their org, which the upgrade never narrows, since the
directory cannot list every org a subject holds tokens in; an operator narrows one by its
jti ([deprovisioning](../operations/sso.md#deprovisioning-without-scim)). A revocation in
`-` or in an org the deployment does not know (no configuration names it, no namespace of it
is registered, and with no router under the ClickHouse authority its own org directory holds
no row of it, in any state) is refused, since it would refuse no token
(`subject_revocation.unknown_org_refusal`).

Operator cutoffs only advance. Every cutoff writer holds the same subject lease while
reading and writing the cutoff. Revoking an account records every directory spelling
before token-list housekeeping, so a busy token name cannot leave its login subject active.
Token lists mark only permanent revocations; temporary suspensions leave their rows intact.
Historical cutoffs require every server to run this build: older cutoff writers do not
share the subject lease. During a rolling upgrade, use outright revocation or a cutoff
at the current time; wait until the rollout completes before submitting a past cutoff.

- Until the first load succeeds, every token gets 503 `AUTH_UNAVAILABLE`.
- After that, a ClickHouse outage keeps the last good snapshot for at most
  `LOOM_JWT_REVOCATION_MAX_STALE_SECONDS` (600 s, and it must be larger than the refresh
  interval); past it every token gets 503 again until a refresh lands.
- `/v1/health` reports `revocation_not_loaded` (error), `revocation_stale` (warning,
  once older than `max(300 s, 10 × the refresh interval)`) and `revocation_too_stale`
  (error, past the max-stale bound).

**Why fail closed.** Admitting tokens before the list is loaded would accept a revoked
token on every fresh process, which is when an operator restarts the fleet after
revoking a leaked token. The cost is a short 503 window at boot.

**Sender-constrained tokens** (RFC 9449 DPoP, `server/auth/dpop.py`). A bot that sends a
`DPoP` proof to `/oauth/token` for client credentials, a workload exchange, or a delegation
code or refresh grant gets a token bound to the proof's key: its `cnf.jkt` claim is the
key's RFC 7638 thumbprint, answered as `token_type: DPoP`. A token is bound only while
`auth_sender_constrained_tokens` is `on` and every live process checks the binding
(`dpop.SENDER_CONSTRAINED_MIGRATION`); otherwise the header is ignored and the token is a
bearer token. A person's sign-in is never bound. The proof is checked before the grant spends
its assertion or code, so a refused proof (400 `invalid_dpop_proof`) leaves them usable.

A bound token is served, on every route and transport and whatever the setting says later,
only with `Authorization: DPoP <token>` and one `DPoP` proof for the request
(`dpop.enforce`, called from `jwt.authenticate_token`). The proof is a JWT of type
`dpop+jwt` signed with ES256, EdDSA, RS256 or PS256 (an RSA key of 2048 to 4096 bits whose
exponent fits 32 bits, so a key the caller picks costs no more to check than a usual one) by
the public key in its `jwk` header, whose thumbprint must be the token's `cnf.jkt`; it names
the request's method (`htm`) and URL (`htu`, compared without query and fragment, scheme and
host in lower case and the default port dropped, against the path at the issuer origin the
metadata advertises and at this host's own origin), carries the token's SHA-256 (`ath`), and
was made within the last 60 seconds (`jwt_leeway_seconds` either way). Without the scheme or
a proof the request is refused 401 with reason `dpop_proof_required`; with a proof that fails
a check, two proofs, or a bearer token sent under the DPoP scheme, `dpop_proof_invalid`.
Either refusal adds the challenge `WWW-Authenticate: DPoP error="invalid_token",
algs="ES256 EdDSA RS256 PS256"`. A `jkt` that is not a thumbprint refuses the token; a
`cnf` without `jkt` (a certificate's `x5t#S256`) binds nothing here. A child token minted
with a bound one is not bound: the binding stops a stolen token from being used without its
key, and a child is minted only by a caller that proved it.

No server nonce is asked for and no proof `jti` is remembered. A replay store would have to
be shared by every replica and cost a write per request; one per process stops nothing
behind a load balancer. So a proof captured with its token (by a logging proxy, say) can be
replayed within its 60 seconds, for the same method, URL and token, which is a bound
narrower than a bearer token's hour. The SDKs make a new P-256 key for each process, never
written down, and sign the URL the server's metadata names, so a bot reaching Loom by an
internal address still signs the URL the server checks.

**Security events** (`server/auth/security_events.py`). An identity provider pushes
security event tokens (RFC 8417, push delivery RFC 8935) to `POST /v1/auth/security-events`
as `application/secevent+jwt`. `auth_security_event_transmitters_json` names each
transmitter by its issuer, with its keys URL, the audience its events name this receiver
by, and the orgs it reaches by name (no `*`); a transmitter is never also a token issuer.
An event verifies only against its own transmitter: an asymmetric signature by one of its
keys (`issuer_keys`, never a federated one), its audience, an `iat` at most a day old, a
`jti`, and exactly one event. A session-revoked event (OpenID CAEP) whose subject is an
email (RFC 9493 `email`, or a `complex` subject whose `user` is one) names a person only in
a listed org this cell holds (`tenancy.is_held`) that has an account with the email
verified (`aliases.verified_tie`). There it revokes every token issued before the event's
`event_timestamp` (else its `iat`) to every spelling the org's directory pairs with the
email (`subject_revocation.revoke_in_org` with a cutoff, recorded by
`security-event:<issuer>`). Sessions end and a later sign-in works; every replica reloads
revocations within `jwt_revocation_cache_ttl_seconds`. Other events, subject formats and
emails are accepted (202) and ignored.

The revocation holds in that listed org alone, as `/v1/admin/revoke_subject`'s does, and
the sign-in sessions and bot tokens it ends are the subject's in that org. So a
transmitter's `orgs` decide whom it may name and where: an email no listed org has
verified is ignored, so a transmitter cannot end the sessions of a person outside its
orgs, and one it may name loses their earlier tokens in each listed org that verified it.

An event that fails a check answers 400 with its RFC 8935 code (`invalid_request`,
`invalid_issuer`, `invalid_key`, `invalid_audience`); keys or stores that cannot be read
answer 503 with `Retry-After: 30`, which the transmitter retries, and the setting unset
answers 404. A session-revoked event naming an email is remembered by its issuer and `jti`
once handled, for the day its `iat` lets it verify, in the sign-in state every replica
shares: a replay answers 202 `ignored` and reads and audits nothing. A delivery that failed
is not remembered, so the transmitter's retry finishes it. An `event_timestamp` later than
the event's `iat` (with `jwt_leeway_seconds`) is refused, so even a redelivery's cutoff
never passes the event's own time. The receiver reads no bearer and acts on no caller's org, and logs no subject or event:
`loom.auth.security_events` counts each outcome. Each cell revokes only for the orgs it
holds, so a deployment of several cells registers the receiver of each cell with the
transmitter.

**A claim goes no further than the grant.** A token names namespaces, and a flat token's
claim on one would otherwise admit it with the token's own role. Where the subject holds a
grant row on the namespace, of any status, the claim is capped at that grant instead
(`authz.claim_cap`): a revoked or lowered grant ends every older token's claim there, a
pending or rejected request caps it at no access, and a scoped token keeps its own role
there capped at the live grant. A namespace the subject never held a grant on (a `loom
mint-token` claim) keeps the claim; grant rows are never deleted, so a revocation is never
forgotten. A `*` claim names no namespace, so no grant caps it, and a platform
administrator's own authority on a namespace that is not a repository is not capped
either: neither comes from a grant.

- The subject's rows, under every spelling the directory ties to it, are read in one
  statement per (org, subject) into a per-process cache (`server/core/grant_cache.py`) kept
  for `grant_cache_ttl_seconds` (10 s). A grant write in this process drops at once the
  entries whose read covered the spelling it wrote, and any read in flight; a write to the
  accounts that tie a person's spellings, to the links that verify an account's email
  (`loom.sso_links`), or to a person's email aliases (`alias_rows.write`, and a user
  erasure's deletion of them), drops the org's.
- Every other process, on this server or another, drops the org's entries within
  `acl_watermark_poll_seconds` (1 s). The write adds one change for its org to
  `loom.acl_versions` (a `SummingMergeTree`, counted per org and kind of change), and each
  process reads `sum(changes)` per org and kind with sequential consistency; an entry read
  before its count moved is not served. A sum only grows, so neither a merge nor a writer's
  clock can hide a change. A process whose last good poll is older than
  `acl_watermark_max_stale_seconds` (10 s) serves no cached grant and reads per request. The
  TTL bounds a change whose watermark row was never written, and a change made by a build
  that predates the table.
- Under the Postgres authority each web process hears the watermark,
  `loom.cache_generations`, on a listen session of its own, and reads it every
  `acl_watermark_poll_seconds` while that session is not verified, with the same stale bound
  ([storage layout](storage-layout.md#cache-generations)).
- Under the ClickHouse authority, a request served an entry in the second half of its TTL
  starts the entry's next read without waiting for it, so the subject's next request after
  the TTL finds that read's entry instead of waiting for one. An entry is read ahead once,
  and only while the ClickHouse pool has a free slot for it. No entry is served past the
  TTL, and a read that ran across a change is not served, as for any read. Every value the
  cache keeps per org is read ahead the same way. Under the Postgres authority nothing is
  read ahead: the grant and group reads are Postgres index lookups, and a request past the
  TTL of an org value waits for its read.
- A failed re-read serves the cached entry while it is younger than
  `jwt_revocation_max_stale_seconds`, the bound a token check already lives with, and
  answers a retryable 503 past it.

**A child token reaches a collection as far as its creator does.** A token minted from
another (a personal token, a service-account token, the assistant's answer token, all
through `server/auth/delegation.py`) is held on a collection to the role its creator holds
there through grants alone, read by the rule `sharing.granted_role` defines: the creator's
own grants, its groups' and `everyone`'s, on the collection or on a collection above it,
and a `public` grant on the collection itself at `viewer`. The mint reads it
(`delegation.creator_role`) and the gate reads it again on every request, as the creator
cap of `sharing.roles`; the token's own principals and claim still decide what it reaches
inside that cap. Any other namespace keeps the creator's direct grant
(`authz.grant_role_for`), so a service account's inheritance from its own creator does not
count there.

- A child never reaches further than its creator reads at that moment. Group and
  `everyone` grants are part of what the creator reads, so a cap below them would hold a
  child narrower than the rule the rest of the gate applies, and `grants.invite` checks
  an invitation's maker by the same rule.
- The cap is read on each request from the cached grant maps and group memberships the
  creator's own requests read. Removing the creator from a group, or revoking the group's
  grant, ends the child's reach once that cache drops the change, as revoking the
  creator's own grant does.
- The child's own claim still caps it: a token asked for `viewer` on a collection stays a
  viewer there, whatever its creator holds.
- Groups are read per org, so a group of the same name in another org grants nothing.
- A `public` grant counts for a child as for every caller: on the collection it names, at
  `viewer`, never on a collection below it.
- A grant, group or tree that cannot be read refuses: the mint refuses the namespace and
  notes the failed read, and the gate answers as for any grant it cannot read.

**One exchange per credential.** `/oauth/token` spends a code or refresh token by
compare-and-set in Keeper, so of two concurrent presenters exactly one wins; see "Each
credential is spent exactly once" below. A read that fails answers a retryable 503 and
leaves the credential usable.

Every token an OAuth exchange mints takes its issue time before it reads the subject's
revocations from their store (ClickHouse, or Postgres under the Postgres authority), so a
`revoke-token --subject` that landed while it ran still postdates the token.

## Authorization

### Roles

`Role` (`server/operations/base.py`) is ascending:

```text
VIEWER < WRITER < ADMIN < ORG_ADMIN < PLATFORM_ADMIN
```

Each op declares `required_role`.

- Grants and a scoped token's `ns_roles` hold only `viewer`, `writer` or `admin`. An
  `ns_roles` entry naming anything else confers nothing.
- A flat `roles` claim may name any role, so a gateway can sign `org_admin`, and its token
  then reaches what an org admin's does
  ([what an org admin reaches](#what-an-org-admin-reaches)) though no `loom.org_admins` row
  names its subject. Loom assigns it at sign-in to a subject whose `loom.org_admins` row is
  live, on a cell and, with no router, under the ClickHouse authority: the row is written
  when the subject redeems its org's owner claim ([owner claims](cells.md#owner-claims)),
  when it is a personal org's first account ([platform sign-in](cells.md#platform-sign-in))
  or when an org admin or platform admin makes it one
  ([what an org admin reaches](#what-an-org-admin-reaches)). Removing it ends that org's
  `org_admin` tokens of the subject, never the same name's tokens in another org. No new
  account takes a name holding a live `loom.org_admins` row: self-signup refuses it as a
  taken name and JIT sign-in passes to the next name, but for a personal org's first
  account, which becomes its admin anyway, so its retry takes the row its failed sign-in
  left. A row a failed redeem left live therefore makes nobody else an org admin.
  `loom mint-token --roles` mints `org_admin` too, but only for a subject whose
  `loom.org_admins` row of the token's org is live: `server/cli/access.py`
  (`_org_admin_refusal`).
- Self-signup and agent sign-up make the name the account's subject, so they refuse a
  trusted caller's subject, a platform-admin handle and any subject holding an unrevoked
  grant (a pending join request included), a namespace, an unrevoked token, a task inbox's
  owner or poster, a poster rule or a task's poster in the org, answering as for a taken
  name, and their tokens carry `writer` only. A grant reserves its subject's name whoever
  wrote it, since a grant to someone who has not signed up yet is the power a stranger
  typing that name would take. A namespace admin can therefore reserve names by granting
  them, a self-signup account on its own namespace included, so the names one account
  holds back are bounded by the op rate limit on its grant and inbox writes (an inbox
  lists up to 200 posters), not by the sign-up rate; each row names its `granted_by`, and
  revoking the grant frees the name, as removing an inbox poster or a poster rule does; a
  task's poster stays reserved while the task row exists, a deleted one included, and
  under the Postgres authority, whose retention of ended tasks deletes rows, while any
  event of the task is left, since a poster cursor serves those to the subject. Any
  other row that names a subject reserves nothing, so name an email subject in it. The
  reservation covers the rows that exist when the sign-up reads them; one written to a
  name while its sign-up runs lands on the new account.
- `platform_admin` is written into the token at login for entries of
  `LOOM_PLATFORM_ADMINS` (`platform_roles` in `server/auth/login.py`). A handle matches a
  password account; an email matches only an OIDC-verified sign-in. Self-signup emails are
  unverified and never confer a role, and self-signup refuses a listed handle as a name, so
  a handle promotes only an account that existed before it was listed. An OAuth refresh
  re-derives the role and never promotes.
  An OIDC sign-in whose verified ID token, completed from UserInfo where it lacks the claim
  (the OIDC and OAuth paragraph of [identity modes](#identity-modes)), lists
  `LOOM_OIDC_PLATFORM_ADMIN_GROUP` in its `groups` claim gets the role too
  (`oidc.in_platform_admin_group`): whoever manages that group at the provider decides who
  administers the platform. A refresh keeps a role so conferred only while the ID token the
  provider issues with it verifies and, completed from UserInfo as at sign-in, names the
  same verified email and still lists the group (`_still_in_admin_group` in
  `server/auth/oauth.py`); that ID token is checked without a nonce, since it answers
  Loom's own back-channel token request.
  While discovery or the provider's keys cannot be fetched, or its UserInfo endpoint is
  unreachable or answers a 5xx or 429, the refresh answers 503 and puts its token back, so
  an outage ends no role; a key the cache lacks is fetched at once (`oidc.signing_key`), so
  a key rotation ends none either.
  A bot registered `--platform-admin` gets it in every machine token, as a flat token over
  every namespace (`_machine_tokens` in `server/auth/oauth.py`); such a bot names no
  namespace, tells no agents apart and, as a trust, matches every claim exactly.
  Only a person signed in as a platform admin, or an operator on the host, registers one:
  `/v1/admin/bots.create` refuses the flag to every service account's token, so a token
  holding the role cannot mint itself a lasting successor, and a third-party client's
  session reaches no admin route ([who wields the role](#who-wields-platform_admin)).
  Over the API the person is one every org of the namespace directory, and on a cell every
  org the cell holds, admits, since the bot's tokens act in every org: any other caller
  answers 403 `AUTH_INSUFFICIENT`, the same for every body whose org admits the caller,
  and 503 while the orgs or a decision cannot be read.
  `loom bot create --platform-admin` on the host asks no org.
  `loom mint-token --platform-admin` mints it only for a non-agent `sa:` subject, for at
  most 90 days, and audits each mint.
  Both token issuance paths require a fresh fleet view with every replica protecting
  human credentials, including processes outside the deployment that beat into the same
  `loom.instances`; an older replica could accept the token on an unprotected SSO route.
  Both checks read the heartbeats afresh and leave the kind-filtered replica cache
  unchanged.
  Before a rollback starts an older replica, disable admin bots and revoke standalone
  CLI-minted admin subjects or tokens.

#### Who wields platform_admin

`platform_admin` spans every org, so it counts on a token only where its principal wields it
itself (`AuthorizationClaims.wielded_roles` in `server/auth/jwt.py`): the token has no
`ns_roles`, acts for no other subject (`X-Loom-On-Behalf-Of`), was made from no other
token (no `creator` or `parents`), and was minted outside a sign-in session or in one of
Loom's own (`first_party`: the dashboard, and the device grant `loom login` uses). An
operator's `loom mint-token --platform-admin`, a platform-admin bot's machine token and
a password sign-in's token qualify. On any other token the role counts as `writer`, the
role a sign-in carries without it: a third-party client's OAuth session
(`oauth.issue_tokens` gives it the grant's roles with `first_party` false), a scoped or
delegated token, and a subject a trusted caller acts for.

`has_role` reads `wielded_roles`, so every check that admits `platform_admin`, or a role
below it such as `org_admin`, applies this one rule: the gate and its org check
(`authz.may_act_in_org`), the repository read authority, the `/v1/admin` routes
(`namespace.adopt` and `bots.create` included), the collection gate (`sharing.check`), the
org-wide rollups (`context.reads_every_namespace`), the erasure handlers and a blacklist
pattern of `org` or `global` scope. The checks that read the token's own role read
`wielded_roles` too: the delegation ceiling (`delegation.ceiling_role`), the search `top_k`
ceiling, the restricted gate's own-role factor and a collection's claim limit. The
`/v1/admin` gate judges the identity the op endpoint runs the call as
(`gateway.effective_auth`) and refuses a call acting for a subject whatever its token holds,
`org_admin` included, and whatever `/v1/whoami`'s `wielded_roles` lists for it: an admin
route acts and records under its caller's own name, so it serves no such call and writes no
audit row for one; its refusal says so, naming `X-Loom-On-Behalf-Of` and no role.
`/v1/whoami` lists the roles as minted in `roles` and the flat roles the checks count in
`wielded_roles` (a token with `ns_roles` acts by those), which the dashboard's role checks
read, so a token that holds `platform_admin` without wielding it is offered no platform
page. Its `reads_org` says whether the gate admits the token in its own org past its claim
and grants (`context.reads_past_claims`: an org or platform admin's own reach, or a flat `*`
claim in a tenant org); the dashboard then opens a link to a namespace its list does not
hold, and reads an admin claim of a token that is not delegated as admin on every namespace.
`wielded_roles` and `reads_org` describe the identity a call sent with the request's
`X-Loom-On-Behalf-Of` runs as, so a trusted caller acting for a subject sees its
`platform_admin` counted as `writer` and no admin's reach. A refusal that turns on the role
says it counts as `writer` and why. One rule decides where (`authz.wielding_admits`): the
token holds the role without wielding it, and the role wielded would admit the call; a token
that wields the role or never held it gets no note. Where no namespace binds the check (an
org-level role, another org, a check `platform_admin` passes anywhere) the role alone
decides, and so it does on a namespace the token's claim covers, where only the role is
short. Otherwise the namespace must be a tenant org's (not blank, `-` or `*`) and no
mirror's or code store's name, and what kind it is decides: platform reach covers any but a
repository, at writer or above only inside the token's `ns_write` claim
(`authz._reach_covers`, the shape `_platform_covers` asks with the registry's answer), and
the repository read authority adds a repository's read.

No refusal tells what a namespace is to a caller that cannot read it, except the
restricted gate's note (below). The gate's other refusals decide the note on the kind,
which their join hint tells anyway on any but a closed repository (`_access_hint`, after
the note where both apply). A handler that takes a yes or no from `authz.row_in_scope`
and refuses in its own words (`authz.scope_refusal`), and the MCP refusal of a code or
tracker index, which replaces the gate's message, decide it on the kind only where the
caller reads the namespace (`authz.wielding_admits_read`); over MCP that is the gate's
own note (`authz.UnwieldedRefusal`), as HTTP gives it. Elsewhere a read's refusal has the
note from the token and the name alone, the same for a restricted namespace and a missing
one, and a refusal above a read has none; the MCP namespace screen, which refuses any
call on a namespace the caller cannot read, follows the call's role the same way.

A closed namespace takes no join, and to a caller with no grant or request there
`namespace.join` answers it as a name that does not exist; `code.repos` and
`namespace.browse` leave it out, but for a flat admin (the adopt path; a delegated token
only where its creator holds an admin grant in the org, `authz.lists_as_flat_admin`). So
a closed repository's refusals carry no join hint, and a token whose claim does not cover
it is refused in a missing name's words; only the note, for a token holding
`platform_admin` without wielding it, still tells the two apart, as the restricted gate's
does. A scoped token's grant hint stays where its claim names the repository, since a
grant admits there. The gate reads the rule from the org's classification snapshot, read
before the refusal, which notes each closed row (`directory().may_be_closed`). With no
snapshot held, or one whose read began `LOOM_JWT_REVOCATION_MAX_STALE_SECONDS` or longer
ago, every repository may be closed: no repository's refusal has the join hint, and a
token whose claim does not cover the repository is refused in a missing name's words.
Under Postgres so may a repository a notice named since the snapshot was read, and every
repository while a move that names no row has left the head with no snapshot of the org,
until the row is read again. The MCP namespace screen keeps a closed namespace from such
a caller as it keeps a restricted one, unless the token's claim names it, which the
gate's refusal answers (`namespace_membership.kept_from`): a near name or a branch
spelling resolves past it. A missing name's suggestions leave a closed or restricted
namespace out unless the claim names it or the caller's own sign-in holds a live grant there
(`authz.naming_predicate`), for a member's other tokens too, which find it in `code.repos`
(`namespace_resolve.suggestable`), and past that staleness limit they leave out every
namespace the claim does not name and the caller's sign-in holds no live grant on. Only a
code read of a missing name that is near no suggestion is offered such a namespace: the
repository of its own connection (`X-Loom-Code-Scope`, else `X-Loom-Repo`), where the caller
is told of it (`source.resolve_code_source`). A code call that names no namespace, where the
deployment sets no default one, is refused naming the code namespaces the caller reads in
the org the call acts in: the entries `code.repos` lists to it as readable
(`repos.readable_namespaces`), never one it lists request-only or leaves out. The directory
is read for that org's entries alone: no statement of the lookup names another org's. A call
that names no namespace draws no rate-limit bucket, so the lookup draws `code.repos`'
buckets itself before it reads anything, from a slot of its own per caller and in that org
(`source.code_names_rate_limit`). With those empty, or the limiter failing, nothing is read:
the refusal points to `code.repos` and carries no `namespaces`, where an empty list says the
caller reads none. For an MCP connection that says nothing of its checkout the same lookup,
under the same buckets, also gives the repositories its startup instructions name and the
only readable one, which answers its code reads (`source.readable_code`). It is kept for 60
seconds per org, token and subject, never when it is empty or a read of it failed, and
decides no access: the gate authorizes each call on the namespace it gives, so a grant
revoked since is refused. What is kept is the caller's own. A default of the deployment that
such a connection's caller cannot read is passed over: its only readable repository answers,
or the refusal names those it reads (`gates._default_not_read`), and a caller that reads
none is refused on the default. A call with no token gets a repository this way only on a
single-user server, where it reads them all; a server that signs its callers in gives it
none, its MCP endpoint in `open` mode included. A call for an audience is never answered
from the only readable repository, and its refusal looks up the namespaces both the caller
and the audience read. A token bound to an audience, and a bot that must name one, are told
of no repository at startup.

So no refusal offers a remedy that would not admit the call, with three windows. The note
and the join hint read a namespace's kind from this process's snapshot
(`_is_code_namespace`), while the gate reads a repository from the registry
(`directory().is_repository`). A repository registered since the snapshot last refreshed
is refused as a repository at writer or above, and that refusal can carry the note and no
join hint until the snapshot holds it. And the join hint reads the closed rule from the
classification snapshot, which refreshes on its TTL while reads succeed and stays the
last good one while they fail, until its read began
`LOOM_JWT_REVOCATION_MAX_STALE_SECONDS` ago: a repository closed since it was read can
still get the hint until then, though the join answers it as a missing name, and one
opened since then gets none. Under Postgres a repository closed since gets no hint once
the change's notice reaches the process. And the refusal of an MCP connection that says
nothing of its checkout names namespaces from the list kept for 60 seconds: one whose
grant was revoked within that time can still be named, and the gate refuses it.

A restricted namespace's note is its gate's (`_check_restricted`): on a repository read,
which a token wielding the role reads on its own authority whether or not the claim
names the repository, and on the own-role factor when the direct grant reaches the role;
any other restricted namespace the claim does not name refuses without it, and an update
of a restricted namespace and the restriction of a standard one
(`namespace.admit_restrict`) read the gate's answer (`authz.restricted_refusal`). The
gate's message is a missing name's for a token whose claim does not cover the
namespace, and the generic line for one whose claim covers it (by name or `*`), so its
note is the one thing that tells a token holding the role whether a restricted
namespace it cannot read is a repository. A delegated token refused on its creator's
grant gets none, and a namespace-scoped token (one with `ns_roles`) refused on its role
for a namespace gets none: no scoped token wields the role, and the refusal names the
token to mint. Neither transport adds it to a
refused subject (`ActedForRefused`), and the error envelope adds it to no 403: one the
role does not decide (a restricted namespace made public, a poster an inbox's policy
denies, `TASK_POSTER_DENIED`) would name a remedy that does not exist, and
`memory.apply` carries a row's refusal in its answer.

The refusals that carry it (`tests/unit/test_platform_authority.py` lists each function
that decides it):

- the gate's;
- a route's refusal of another org (`admin_routes.refuse_foreign_org`,
  `tenancy.refused_because`, `task.watch`), and the MCP org check;
- the MCP refusals of a namespace, collection, code or tracker index the token may not
  read (`mcp_auth._not_accessible_result`, `access_refusal.refusal`);
- the update of an existing namespace (`registration.not_admin_error`) and, on the
  restricted gate's own-role factor only, the update of a restricted one and the
  restriction of a standard one;
- a shared document source, a tracker source's rotation or removal, an inbox's owner or
  admin side, a post to an inbox and a task watch;
- a copy, a copy rule's save, run or deletion, a cross-promotion, a procedure fork, a
  coverage watch, a code fan-out, an owner report and a verification;
- the `/v1/admin` gate, the collection gate and an instance transfer;
- the erasure refusals of a mirror, of a scope the token does not administer and of an
  export of a user, a namespace list or a per-user section of a person's export without
  the org-wide view;
- a blacklist scope, an assigned source's removal, the self-service repository rule and
  a git proxy identity.

Every other refusal gives its own reason only. The `namespace.restricted_access` audit
row of a token holding the role without wielding it records the counted roles beside the
minted ones (`wielded_roles`).

A trusted caller holding the role acts for subjects of its own org only, unless its
token is org-wide (`*`), and there holds `writer` on its claim plus the subject's grants.

A third-party client's session keeps the person's claim, at `writer`, and their grants:
through it the person reads and writes their own namespaces and administers the standard
namespaces their grants let them administer. In a restricted namespace the own-role
factor counts that `writer`, so an admin grant there admits no admin op through the
session, as through any sign-in that carries `writer`. An admin reach over every org
would let a client the person approved for their own memory grant lasting access
anywhere, adopt an orphaned namespace or erase another org's data.

#### What an org admin reaches

An org admin administers its own org: every standard namespace of it, at each role up to
`admin`, whatever its claim names and whatever grant it holds there (`authz.org_reach` in
`server/auth/authz.py`), as a platform admin's authority covers every org's. It takes the
conditions platform reach takes: the namespace's org is the token's own (a `*` org reaches
none), the token holds `org_admin`, and its principal uses it itself
(`AuthorizationClaims.principal_own`: no `ns_roles`, no subject acted for, no `creator` or
`parents`, and no third-party client's session). On any other token, one whose org is `*`
included, an `org_admin` admits on no namespace past the token's claim and grants, and
changes neither who is or becomes an org admin nor how the org's people sign in (below), so
an org admin cannot hand its reach to a client or an agent, nor reach it again through one.
Such a token erases a namespace or a session only where its claim or a grant makes it the
namespace's admin. It holds no org-wide view either (`authz.org_wide_admin`): it neither
erases nor exports a user or a namespace list (`erasure.request`, `erasure.export`),
previews a speaker across namespaces or under `["*"]` (`erasure.speaker_preview`) or erases
one across namespaces (`erasure.request`), lists the org's legal holds, adopts an orphaned
namespace (`/v1/admin/namespace.adopt`), nor pushes the org's SCIM groups
(`/scim/v2/Groups`, where the deployment's SCIM token still does), and `erasure.status` and
`erasure.list` show it the sagas of the namespaces its claim and grants reach, not the
org's. An impersonated token or a third-party client's session of the org keeps the role for
the org's other ops that name no namespace, such as its accounts, settings and policies
(`authz.org_admin_of`); a scoped token passes none of them, its authority being its
namespaces, and Loom's delegation never gives a token `org_admin`. A token of `*` is the org
admin of no org: it passes none of them, nor a handler's own check for an org admin of the
org (the org's extraction rules, the addition, sweep or removal of an org-scoped blacklist
pattern, a global pattern's sweep, a source's registration and its stored approval); on an
org host, neither does a platform admin's token of `*`, which counts as `org_admin` there,
though a source it registered elsewhere keeps its approval, which is judged off any host
(`source_registration.Approval.validate`). The org-wide rollups show a token its principal
does not use itself what its claim and grants reach, and a token of `*` what they show a
member, whatever its claim: the namespaces its claim names and its grants reach
(`context.reads_every_namespace`). The reach never covers:

- a restricted namespace: the restricted gate runs first and asks for a token that names
  the namespace and a direct grant, which the org admin gives itself in the open (below).
  Its refusal of an org admin's own token says the namespace is restricted and names
  `grants.create` as the way in, since an org admin administers access there anyway;
- a repository, which its maintainers administer, as with platform reach. Platform reach
  counts a registry row as a repository only while code self-service is on, as the
  snapshot does. Org reach counts a configured entry or a registry row whether or not
  self-service is on: an org admin is the narrower authority, and turning self-service
  off must not open a repository to it, so it fails closed;
- a collection, which `sharing.check` decides;
- another org's namespace.

`ns_write` still bounds its writes. The default namespace a call lands in leaves the reach
out (`CachedGate.admits_without_reach`), so an org admin lands in a namespace of its own,
not the first of its org's.

**Access administration** (`Operation.administers_access`, `authz._administers_access`). An
org admin's own token (`authz.holds_org_admin`: one that holds org_admin itself, never a
platform admin's token of the org) administers access on every namespace of its org but a
personal collection, the three kinds the reach leaves out included, a shared collection only
while the collection tree holds it. The ops that change or list who has access
(`grants.create`, `grants.list`, `grants.resolve`, `grants.revoke`, `grants.approve`,
`grants.invite`, `grants.list_invites` and `grants.cancel_invite`) pass the gate for it
before the collection gate, the restricted gate and repository admission, and `ns_write`
bounds them at writer or above as it bounds the reach. Adoption and a claim's release
(`/v1/admin/namespace.adopt`, `/v1/admin/claim_release`) admit it on a restricted namespace
too (`namespace_classification.may_administer`). For the grant ops the gate's label step
still runs last, so on a namespace with a default label they admit the org admin only where
it reads every namespace the label names ([labels](labels.md#reading-a-labelled-namespace));
adoption and a claim's release read no label. An invitation link to an address no account
holds still stands on its maker's own admin grant (`invites._maker_admin`), and a grant of
a collection to `public`, whose dry run counts what the collection holds, on its caller's
(`public_grant.handle_public_grant`;
[public grants](../features/namespaces-and-sharing.md#public-grants)): an org admin grants
itself admin before either. The namespace's classification is read first, so
each such act on a restricted namespace writes its `namespace.restricted_access` audit row
beside the op's own audit row and the governance journal's grant rows, and a classification
that cannot be read refuses. That is the audited self-grant: reading stays a grant's, and
after `grants.create` to itself the org admin reads a restricted namespace as any grantee
does, from its own sign-in once the grant cache hears the grant, or from a token that names
it. A personal collection is one person's, and no org admin grants itself into it. Every
other token, a delegated or third-party session of an org admin's included, keeps the gate
as it is. Why: no namespace is ever left without anyone who can administer it, and reading
is gated exactly as for anyone else. `grants.pending_for_me` lists an org admin the requests
on every namespace of its org with no admin, the ones `grants.approve` admits it to decide.

The org-wide rollups read the same reach (`context.reads_every_namespace`,
`context.every_namespace_scope`): `audit.list` and `learnings.quality` with no namespace,
`agents.connected`, `cost.summary`, `cost.budget_status`, `cost.agent_summary`,
`ops.incidents`, `ops.projection_failures.list`, `.resolve` and `.retry`,
`knowledge.legal_hold.list` across the org, and the hold waits of `erasure.status` and
`erasure.list`. Each leaves out what the reach does not cover: the restricted namespaces
the org admin holds no grant and claim for, the collections it cannot read, and every
repository that its claim, a grant or the repository's org-wide readability does not admit
(`context.repositories_hidden`). An erasure that spans namespaces files its audit rows
under `-`, which the reach admits, so `audit.list` across the org or of `-`, and the audit
rows of `erasure.export`, decide each `erasure.*` row there apart
(`erasure_audit.erasure_rows_shown`). A saga's rows, tied by its erasure id, show only when
its `erasure.started` row names no namespace left out, and a speaker `erasure.request`, an
`erasure.speaker_preview`, or a person or namespace-list `erasure.exported` row only when
its own subject names none (an export's record keeps the names the export read, as a
saga's `erasure.started` row does, and a person export's the namespaces of its request; a
build N-1 replica's record of a list keeps the list as sent, and a stored value that is no
list is read as one name); a speaker saga's, request's, preview's or person export's row
also needs every collection it names to be one the caller reads, as `erasure.list` decides
a speaker saga.
A saga that names only mirrors and code stores is one exception: `erasure.list` shows it
to a platform admin alone, while its audit rows, which name none of them, show to an org
admin too. A user's request, export and export record, and the record of an export of `-`,
name no namespace and show. Any other `erasure.*` row under `-`, such as a namespace or
namespace-list request whose subject keeps the scope as a hash that a short list of names
would reverse, shows only to a caller from whom no namespace or repository is hidden. None
shows when what the reach leaves out cannot be told. A rollup whose repository registry
cannot be read answers nothing. `ops.incidents`, and `ops.health` with no namespace, read
only the whole org, since a caller that reads part of it could subtract the namespaces it
reads from the org's counts: they answer `not_permitted` where a restricted namespace or a
repository is left out and `unread` where the registry cannot be read. `ops.incidents`'
`quota` entry is the exception: any viewer of the org gets it, since it names only the unit
and the share of the limit the org holds, rounded down to a whole percent, with neither the
count nor the limit, so a caller gets no count to subtract the namespaces it reads from.
That is less than the 409 `QUOTA_EXCEEDED` any writer of the org gets at the limit, which
names both. A request reads the org's repositories once
(`directory.repositories_read_once`), then makes one gate check per repository.

An org admin's org-wide reads of a person's data leave the same repositories out
(`context.org_wide_read_hidden`): `erasure.export` of a user or a namespace list,
`erasure.speaker_preview` across namespaces or under `["*"]`, and the namespace, session,
namespace-list and speaker sagas `erasure.list` shows and `erasure.status` serves, where a
namespace-list saga's status reads only the names it holds (`context.org_wide_read_shows`);
any flat token of the org reads a namespace-list saga only where it names none of the
namespaces this read hides from that token, and one with neither that view nor a `*` claim,
or a delegated one, only where the gate admits it to every name. A delegated token reads a
repository only through its creator's live grant or the repository's org-wide readability,
whatever its claim: a `*` claim does not spare it the gate there, and `erasure.list` shows
it the sagas of the namespaces its creator holds a live grant on, as for a delegated token
that names them. An export of a user or a namespace list that cannot tell what to leave out
is refused with a retryable 403 `AUTH_INSUFFICIENT`. An org admin's org-wide erasure does
not leave them out: `erasure.request` of a user reaches every namespace that holds the
user's rows, repositories included, and a speaker erasure's own check admits a repository it
names (`speaker_authz.org_wide_view` with `erasing`), since deleting a person's rows reads
none of them and an erasure must be complete. The request's answer says what it found, and a
speaker saga that names such a repository then stays hidden from the org admin in
`erasure.status` and `erasure.list`, as every read of the repository does. Neither these
reads nor a speaker erasure's own check admit a namespace whose default label the caller
does not hold: the gate reads it as missing to that caller
([labels](labels.md#default-label)).

A namespace, session or namespace-list erasure by an org admin's org-wide view needs
every namespace it names to be one an org-wide read shows the caller
(`handlers._refuse_hidden_namespace`). One that names a restricted namespace the caller
holds no grant and claim for, a namespace whose default label it does not hold, or a
repository its reach does not cover, is refused whole at the request, before any saga,
with the 404 `NAMESPACE_NOT_FOUND` that `/v1/admin/namespace.adopt` gives an unknown
name. A `*` claim covers every repository except one it names where its subject's grant
row is not live (`authz.claim_cap`): such a repository is refused, unless it is readable
org-wide or the token is a service account whose inheriting creator holds a grant there
(`authz._grant_role`), and `erasure.list` and `erasure.status` leave out the sagas naming
one it refuses. The 404 names no reason, but an unknown name's erasure is admitted, so it
does tell a hidden name from a missing one. Only the names sent are read, and a name
refused for sure is refused whatever else could not be read. Otherwise a restricted
namespace's direct grant that could not be read (`authz.grant_role_for` answers no grant
and notes the failure) or an unread restricted set answers a retryable 403
`AUTH_INSUFFICIENT` that names no classification, as the gate's own refusal does. An
unread repository registry answers a 503, which a namespace or session erasure outside
the caller's claim already meets in its admin check, and so does a repository's cached
grant map that could not be read (`grant_cache` raises once no copy within the stale
bound is left). Where both apply, the 403 comes first. No namespace saga is left that its
requester cannot read; a session saga's status still asks admin of the namespace of
anyone but the session's owner. A platform admin and the namespace's own admins erase it.
A collection the org admin's grants do not open is erased, and its saga's status is the
org admin's to read. In `erasure.list` and `erasure.status`, a platform admin that the
restricted gate does not admit to a restricted namespace other than a repository does not
see a namespace-list saga naming it, its own included, as for a namespace saga. One
namespace saga differs: where such a namespace is longer than 128 characters, which no
call can name, `erasure.status` answers that platform admin its namespace or session
saga, though `erasure.list` leaves it out
([a namespace longer than 128 characters](../features/memory/retention-and-erasure.md#a-namespace-longer-than-128-characters)).

**Who may change who administers an org** (`org_admin.own_authority` in
`server/identity/app/org_admin.py`). Every op that changes who is or becomes an org admin,
or how the org's people sign in, admits only a platform admin or an org admin of the org on
a token its principal uses itself, as the reach does: `org.admin.add` and
`org.admin.remove`, `org.sso.set` and `org.sso.delete` (the sign-in connection, whose
`admin_group` makes org admins), `org.issuers.set` and `org.issuers.delete`, and
`org.domain.add`, `org.domain.verify` and `org.domain.remove` (which emails sign in to the
org). Otherwise a token that keeps `org_admin` without the reach, such as a third-party
client's session, could repoint the connection and sign in through it again as a
first-party org admin. Their reads (`org.sso.get`, `org.issuers.get`, `org.domain.list`)
keep the op's role.

**An org's administration is not served over MCP** (`_MCP_HIDDEN_OPS` in
`server/operations/toolsets.py`). An agent that holds an org admin's own token passes
`own_authority` and every role gate, so on MCP the transport refuses instead: an op that
changes how an org's people sign in, which token issuers or mail domains it trusts, whose
directory it trusts or who a person is, and a setting of the whole org, is an
administrator's act over HTTP, an SDK, the CLI or the dashboard, never an agent's. MCP
serves none of the ops above, nor `org.scim.issue` and `org.scim.revoke`, nor
`org.set_identity_source` (the source whose directory gives the org's verified aliases and
the group evidence a source may declare it trusts), nor `person.alias_add`,
`person.alias_remove` and `person.alias_confirm` (an access list that names a proved alias
admits the person), nor `org.set_retention` (a lower value deletes the older rows of every
namespace that follows the org's default), nor `extraction_policy.set` and
`extraction_policy.clear` (every extraction model call of the org runs under the rules as
the operator's text, so text an agent read must not become them), nor
`org.set_model_calls` (on sends the org's data to a model, and off drops queued extraction
work past `LOOM_MODEL_CALLS_OFF_MAX_WAIT_DAYS`): `loom_op` and the tool name answer
`OP_NOT_ON_MCP`. The reads of what an org trusts are hidden with their writes, since they
answer its identity provider, its admin group, the claims a token must carry and the
source whose directory it trusts (`org.identity_source`), which no agent's step needs. So
are `admin.users` (every account's contact email, admin flags and aliases) and the repair
queue of failed projections (`ops.projection_failures.list`, `.resolve` and `.retry`,
whose rows carry other namespaces' keys and payloads). `blacklist.add` stays on MCP for a
namespace's pattern, and a call with `scope` `org` or `global` answers `OP_NOT_ON_MCP`
naming the field (`Operation.person_fields`): such a pattern refuses writes, and its sweep
tombstones rows, in namespaces the session does not work in. `org.retention`,
`org.model_calls` and `extraction_policy.get` stay callable: each reads one setting.
`delegation.admin_consent.list` stays callable too: it lists the org's group consents cut
to the admin's view, and granting or ending one is hidden. The cost is that an org
admin's agent shows nothing of the org's sign-in connection, issuers, domains, identity
source, accounts or projection failures and changes none of these settings, and the admin
uses the dashboard, `loom call`, `loom guardrails` or the SDK. Every op that declares the
`org_admin` or `platform_admin` role, and every op of the `org`, `person` and `instance`
groups whatever role it declares, is hidden from MCP, or reviewed with why an agent calls
it (`tests/unit/test_mcp_org_admin_ops_hidden.py`). An op of another group that declares a
lower role and asks an org admin's reach in its handler is outside that check.
`erasure.request` is one, and it declares a field only a person gives
(`Operation.person_fields`): over MCP it serves the `session` scope, and a call with
`scope_type` `user_id`, `namespace`, `namespace_list` or `speaker` answers `OP_NOT_ON_MCP`
naming the field, after the op's role check and before the handler runs, so no saga
starts. Such an erasure deletes past the session an agent works in, and a person asks for
it on the dashboard or with `loom erasure`. The ops that erase the namespace they remove
(`collection.delete`, `code.repo.remove`, `code.repo.remove_all`) are hidden from MCP, so
no call there starts an erasure wider than one session: a census walks every op's handler
to the erasure saga and fails on one MCP serves that is not closed this way
(`tests/unit/test_mcp_starts_no_wide_erasure.py`).

What this does not stop: MCP is one transport. An agent that runs commands in a shell
holding an org admin's `loom login` session acts as that admin, and `loom call` sends these
ops without asking. Over HTTP an op admits every token its role gate and its handler admit:
`own_authority` covers the ops it lists, while `org.set_retention`, the alias changes, the
extraction rules and the model-call switch ask only `org_admin` of the org. Give agents
their own tokens.

**Making and removing org admins** (`server/identity/app/org_admin_changes.py`). A platform
admin does it in any org with `org.update` (`add_org_admin`, `remove_org_admin`), an org admin
in its own org with `org.admin.add` and `org.admin.remove`; both run on the org's own cell
(else 409 `PRECONDITION_FAILED`, `reason: "cell"`). An add
needs an account of the org, since a row on a name nobody holds would keep the next sign-up
from taking it, and is audited as `org_admin.granted`; the role takes effect at the account's
next sign-in. `org.admin.add` and `org.admin.remove` answer `changed`: false when the
account already was an org admin, or an earlier call had removed it, and such a call
leaves the row as it is. The op's audit row records it, and so does the row each add and
each removal writes through either op: `org_admin.granted` for an add and
`org_admin.revoked` for a removal, which is where an `org.update` records it. The
answer is the write's own: on Postgres the one statement that grants or revokes says
whether it changed the row, and in ClickHouse the row is read under the org's lease, which
the write is made under. A removal of an account that never was an org admin answers 404.
A removal ends the tokens carrying `org_admin` in the org that were issued to
the subject before it (`revocation.org_admin_key`, audited as a revocation): at once on the
process that served it, and on the others at their next revocation refresh
(`LOOM_JWT_REVOCATION_CACHE_TTL_SECONDS`, 30 s), or, while their refreshes fail, until
their snapshot is older than `LOOM_JWT_REVOCATION_MAX_STALE_SECONDS`, when they refuse
every token. It also ends the stored approval of a source that one of those tokens
registered: each crawl turn and each read of the source's indexed copy reads the cutoff from
the store (`source_registration.Approval.validate`), so the crawl stops and the indexed copy
reads as refused at once on every process. The cutoff is written straight after the
revocation and before the `org_admin.revoked` row, so an audit store that answers slowly
does not keep those tokens in force. A removal whose request is cancelled part way runs the
revocation, the cutoff and the row to their end before the cancellation is raised, so no
revocation is left without its cutoff. `org.admin.remove` refuses the org's last org
admin with 409 `PRECONDITION_FAILED`, `reason: "last_org_admin"`, checked with the org's
rows locked on Postgres and under the org's lease in ClickHouse, so two org admins removing
each other cannot leave none; a platform admin's `remove_org_admin` can.

### The gate

`check_authorized(auth, role, org, namespace)` (`server/auth/authz.py`) runs on every
authenticated call, from `gates.authorize` in both transports:

1. A token acts in its own org only (or `*`, or wielding `platform_admin`): the gate's
   first check (`check_acted_for`, `_check_provisioning`), before any grant read, with
   the SCIM check and, for a subject a trusted caller acts for, its revocation check.
2. A scoped token (with `ns_roles`) on a request missing its org or namespace gets 400
   `IDENTITY_INCOMPLETE`, unless the op is `deployment_scoped` or `row_scoped`; those pass
   on the token's best namespace role in its own org, and the handler of a namespace the
   op names acts for the token only where its map reaches
   ([operations whose handler checks the namespaces](#operations-whose-handler-checks-the-namespaces)).
3. A delegated token (a `creator` claim, minted by `server/auth/delegation.py`) is refused
   when its creator's account is disabled, on an op with no namespace that writes unless the
   creator holds that role somewhere in the org, and on a namespace needs its own claim to reach
   the role (for a write, its namespaces and the write claim it inherits both) and the
   creator's live grant to reach it too (`_check_delegated`; restricted namespaces also take
   the restricted gate). A viewer read of a standard repository needs no claim: one that is
   org-readable admits the token in its own org, and on any other the creator's grant alone
   admits it, as the join is the read. Nothing below applies to it.
4. A restricted namespace goes to the restricted gate, including its repository read
   exception below.
5. A token that wields `platform_admin` ([above](#who-wields-platform_admin)) reads every
   configured or registered repository, including closed and restricted entries. Deployment
   tenancy still applies. This authority admits no repository write.
6. A viewer read of an org-readable code namespace (`LOOM_CODE_ORG_READABLE` or the
   entry's `org_readable`) passes for any principal of that org.
7. A scoped token's `ns_roles` decide for the namespaces they name, in the token's org
   only. Grants are not consulted for them, except viewer reads of a code namespace.
8. A flat token's roles apply to every namespace its claims cover. A token that wields
   `platform_admin` covers every namespace of every org that reaches this step but a
   repository, whatever its claims name, as a `*` claim covers its own org's; an
   `ns_write` claim still bounds its checks at writer or above.
   For a viewer check, a repository is an entry this process's configuration or registry
   snapshot holds (`NamespaceDirectory.code_entry`). At writer or above (a write, or a
   read's admin check), it is also a namespace with an active registry row that is not a
   maintainer's access row, read at the check (`NamespaceDirectory.is_repository`), so
   one another replica added a moment ago is one. `learnings.quality` with no namespace
   and `skill.list` read an org's repositories in one statement at their first check in
   that org when they ask about two or more namespaces
   (`directory.repositories_read_once`), so their registry reads do not grow with the
   number of namespaces they ask about. A call about one namespace reads its row at each
   check. A registry that cannot be read covers nothing there: unless a grant admits the
   check, it answers 503 to retry (who sees unapproved drafts, say, as well as a write),
   as a grant map past its stale window does, so a default pick or a listing that asks
   the gate never passes the namespace over as refused. A directory row's `kind` makes no
   repository.
   Where neither the claims nor platform authority cover the namespace, a live grant in
   `loom.namespace_grants` decides: unrevoked and `active` (`grant_sql.LIVE_GRANT`); a
   `pending` join request grants nothing. A service account with no grant reads its
   creator's. A grant raises a flat token's role, never lowers it. A failed read of
   the grant map serves a cached entry younger than
   `LOOM_JWT_REVOCATION_MAX_STALE_SECONDS` (600 s, [above](#tokens)) that no grant
   change has superseded, and otherwise answers 503; the single grant lookup
   (`authz.grant_role_for`) counts a failed read as no grant, and a service account
   whose own grant could not be read does not read its creator's.

Both transports call the gate through `authorize_op` (`server/code/app/member_writes.py`),
which may admit a call the gate refused for its role. An agent of a workload trust calls
an owner's op (`agents.OWNER_OPS`: `conflicts.resolve`) on its own namespace: it holds the
owner's `admin` grant there, and its token names the namespace as a writer's. The rule
(`agents.owns`) admits it while that grant is live and the gate passes it as a writer,
so another org, an ended trust and a token that may not write there are refused as on
any write. It never applies to a [restricted namespace](#restricted-namespaces), and
it reaches no namespace the agent was lent or granted and no other admin op.
`conflicts.resolve` refuses to retire a locked row (423 `LOCKED`), whoever calls it,
so the rule gives the agent no way past a lock that `memory.delete` refuses it. The op
also records that two definitions of one name both apply
([definitions that differ](../concepts/identities-and-namespaces.md#definitions-that-differ)),
which settles no conflict: that branch (`server/memory/app/definition_allow.py`) checks
`admin` on the token itself, so the agent gets `resolved: false` there and records
nothing.

The owner a first write named reads that namespace's settings (`namespace.get`, the one op
in `namespace.OWNER_READ_OPS`) with no grant there, while they may complete its registration
([registering a namespace](../features/namespaces-and-sharing.md#registering-a-namespace)).
The rule (`namespace.owner_reads`) admits a token of the namespace's org, used by its
principal itself (`principal_own`), within its write claim, that the gate passes on the org
alone at viewer, while the namespace's live row names that subject as owner, as spelled,
carries the first write's `auto-registered` marker, is not restricted, and no other subject
holds a live grant there. It reaches none of the namespace's memory or any other op. When the
row or the grants cannot be read it admits nobody, and the refusal counts as the server's.

The `all_mine` fan-out and the org-wide rollups use the same predicate, so they never exceed
the gate. A platform admin, an org admin's own token of the org and an unscoped org admin's
token of the org whose claim is `*` read the rollups whole. An org admin's token of `*`
reads them as a member does, as a platform admin's token of `*` does on an org host, where
it counts as `org_admin` of no org, and so does a delegated token, through the namespaces
its creator holds a live grant on, as the gate admits it (`context.reads_every_namespace`).

**Why platform authority covers every namespace but a repository.** The role spans every
org: the platform-admin routes, the org-wide rollups (`context.reads_every_namespace`)
and the collection gate (`sharing.check`) admit it whatever its claims name. A person's
sign-in claim names only their own namespaces (`login._identity_from_rows`), and a bot's
or a minted token's claim is `*`, which covers only the token's own org. A gate that
read the role only through the claim would refuse the person the namespace ops the role
stands for, and refuse every platform administrator another org's namespaces. Covering
by authority gives the person, the bot and the minted token the same platform reach; a
`*` claim still adds what it covers as a claim, its own org's repositories at the
token's role. Scoped, delegated and impersonated tokens and third-party clients'
sessions keep their claims: their authority is what a principal handed on, not the
principal's own ([who wields the role](#who-wields-platform_admin)). A restricted
namespace (step 4), a repository's writes, a collection and a mirror or code store keep
their own rules, which run before step 8 or exclude it. Every other namespace is in
reach, a tracker namespace and its sources' administration included, as they are for a
`*` claim in its own org.

A first-party session (the dashboard, `loom login`) keeps the reach whichever program
sends its token, a coding agent included. Loom tells callers apart only by credential,
and any process a person runs can read the credentials on their machine
(`~/.loom/credentials`, `~/.loom/config.json`, `~/.loom/token`) and send them over
HTTP, so a narrower reach on MCP alone would bound nothing. A person who wants an agent
to act with less gives it a token of its own (`LOOM_API_KEY`, or the plugin's token
option, which outranks a saved token), bounded by that token's claims and role. A
third-party client's session token stays with the client the person approved, apart
from their own credentials, so refusing its reach takes nothing from them.

`code.repo.add` names no namespace, so no grant is read for it (a grant is per
namespace, and step 8 has none to read) and the token's own role decides. It asks for
`writer`: the op makes a namespace, its caller's admin grant there and an indexing job
that clones, stores and embeds a repository and can run its build code. A sign-in
(password, OIDC, the device grant) and a sign-up (self-signup, agent sign-up) mint
`writer`, or `platform_admin` for a name in `LOOM_PLATFORM_ADMINS` or a member of
`LOOM_OIDC_PLATFORM_ADMIN_GROUP`, so any signed-in member adds a repository. A token
whose own role is `viewer` does not, and neither does a token scoped to namespaces
(step 2). The ops on an existing index (`code.repo.add_branch`,
`code.repo.set_access`, `code.repo.set_source`, `code.repo.remove`,
`code.repo.remove_all`) ask for `admin` of its namespace, and `code.repo.remove_all`
checks `admin` again on each branch it retires. The server cannot tell a coding agent
that runs on a member's token from the member, so the role keeps an agent from adding a
repository only where the agent holds a read-only token;
`LOOM_CODE_SELF_SERVICE_PLATFORM_ADMIN_ONLY` leaves adding to platform admins
([repositories](../features/code-index/repositories.md#self-service-repositories)).

The tracker source writes name no namespace either (`tracker.source.add`,
`tracker.source.set_mapping`, `tracker.source.rotate`, `tracker.source.remove`) and ask
for `writer` the same way: `add` stores a credential and makes the source's namespaces
and its caller's admin grant on them, and the other three change what every namespace of
the source reads. A token whose own role is `viewer` is refused at the gate, whatever
grants its subject holds, and so is a token scoped to namespaces (step 2). Their
handlers decide the rest while `LOOM_TRACKER_SELF_SERVICE_ENABLED` is on: `add` takes
any such principal of the org, and the other three take an admin of every namespace of
the source.

A branch that `code.repo.add_branch` registers takes the remote of the entry it is added
from, and an operator entry's remote can be a path on the server. The caller names a
branch and no path: the path is the one the operator configured, and the registered row
holds it. Before the row is written the op reads the repository at that path with
`git ls-remote`, as a repository job: inside the sandbox the path is mounted read-only
and the job has no network. A host without the sandbox refuses the op, unless
`LOOM_CODE_SELF_SERVICE_GIT_UNSANDBOXED` admits it, which leaves the op to platform
admins: the read is then a plain process, as the entry's own clone and fetches are
there, on the repository the operator configured. The row is a registry entry with a
local remote, so on a host without the sandbox the workers clone, fetch and index it as
plain processes too, and a history read on a serving host whose mirror is missing or
behind clones or fetches it the same way, unless `LOOM_CODE_SANDBOX_REQUIRED` is set
([which tiers it keeps](../features/code-index/repositories.md#self-service-repositories)).

The path is shown wherever the URL of a network remote is. The admin who added the
branch reads it as the answer's `remote`. Every viewer of the branch's namespace reads
it in what `code.index_status` and `code.repos` return for the branch, among them the
`repo_remote` state of `code.index_status`, the detail of the `cloning` stage and, after
a clone or a fetch that failed, the error of the `fetch` tier's health record, where
only credentials are masked. Viewers of the operator entry's namespace read the same
path for the entry in those places, so a branch shows it to the viewers of one more
namespace.

A branch's row and its answer copy the entry's remote as written, so an operator entry
whose remote the registry cannot hold takes no branch
([which remotes, and what the call answers](../features/code-index/repositories.md#self-service-repositories)).

The URL of a network remote is shown in the same places and written to the server log,
so an operator entry whose `git_remote` holds a user name under `https://`, or a
password under `https://` or `ssh://`, is not read
(`server/code/domain/index/repos.py`, `_credential_in_remote`). The configuration error
names the entry and no part of the URL, and nothing cuts the user info to keep the
entry. The error of an array entry with no namespace names the entry's index and its
keys, and none of its values (`_unnamed_entry`). No other configuration runs under
the skipped entry's namespace: the scalar entry does not stand in for it, and a
`loom code` command that reads the entry, run for that namespace, exits with the
reason (`server/cli/code_run.py`, `_repo_cfg`). A token goes in the entry's
`github_token`, which git receives as an
`http.<url>.extraheader` and which no argv, remote URL, stored git config or
`repo_remote` state holds (`server/code/app/index/gitrepo.py`, `auth_env`).
No clone and no fetch starts for such a URL, whichever entry holds it
(`server/code/app/index/sandbox.py`, `unread_remote_refusal`). `code.index_status` and
`code.repos` return the `repo_remote` state and the remote of the `cloning` stage, and
`loom code stats` prints that state, without the user info of a URL
(`server/code/domain/index/state.py`, `shown_value`), whichever build stored the row.

### Row-scoped operations

An op addressed by an org-wide id alone (a `memory_id`, `erasure_id` or blacklist
`pattern_id`), such as `memory.get_by_id`, gets no namespace check from the transport.
It declares `row_scoped=True` on its `Operation`, and the transport admits a flat token
on its own role and a namespace-scoped token on its best namespace role in the org.
The handler authorizes the caller on the scope that holds the row, on one of two paths:

- **Before the read.** `memory.get_by_id`, `memory.update_by_id` and `memory.verify`
  (by id) resolve the id to the namespaces that hold it (`id_namespace.namespace_for_id`),
  leave out the soft-deleted ones, which hold no memory id
  (`id_namespace.without_soft_deleted`), keep the ones the caller reaches
  (`authz.row_reach`), and read the row only when exactly one remains. A handler that
  calls `memory.get_by_id` or `memory.update_by_id` for a row it read in a namespace
  names that namespace (`id_namespace.namespace_named`): the caller is checked on it
  alone, at the op's role, whether or not it is soft-deleted.
- **After the read.** `memory.redact`, `erasure.status` and `blacklist.remove` fetch the
  row and then check the caller on its scope: `authz.row_in_scope` for a row held in a
  namespace. `memory.redact` names a version, so it acts on the row of a soft-deleted
  namespace too. An erasure saga of a user needs the org-wide view, and a saga over several
  namespaces needs flat membership of the org. An org blacklist pattern of the caller's
  own org needs `ORG_ADMIN` and a global pattern needs `PLATFORM_ADMIN`.

Every refusal on these two paths answers as a missing row does, except those two
blacklist cases, which refuse with 403 since neither pattern belongs to another tenant.

A stored idempotent answer skips the handler, so the transport makes the handler's
checks before it serves one. Every stored answer records each check that admitted the
caller on a namespace while its handler ran (`authz.check_authorized`, which
`row_in_scope`, `row_reach` and `CachedGate` pass), as the namespace and the highest
role admitted there, less the checks a repeat makes anyway: the namespace the role gate
checked and, for a row-scoped op, the namespace recorded as holding the row, each at the
op's role or a lower one. A repeat of the key is served the answer only once
`authz.row_in_scope` admits the caller at each recorded role, in the org the call is
admitted in (`gates.idempotency_check`); a check that cannot be verified and a role name
the build does not know do not serve it. A call that would record more than 32 checks,
or a check of another org, stores no answer. The restricted-namespace predicates, the
org-wide and platform roles a handler reads from the token, the role map and the write
claim a handler reads from the token itself (the membership ops, the new name of
`collection.create`, and a new name of `namespace.register` or `namespace.restore` under
a token with no role map), the join rule of `namespace.join`, the right of the owner a
first write named to complete a registration, a collection a handler reads through the
sharing reads (`sharing.readable`, `sharing.roles`), a collection's `owner` and the
org-wide view's admission of a repository through the token without its own reach
(`CachedGate.admits_without_reach`) record nothing. A stored answer whose handler
admitted the caller by one of these is served to any token of the same org, subject and
pinned end user through the same parties that passes the role gate and the checks the
answer records: a token whose role map does not reach the namespace reads the answer the
first call was given, and so does a repeat of a join once its grant is revoked or the
namespace closed; nothing is written for either.

`namespace.join` and the org-wide view of an org admin's erasure take the label step
outside the gate (`namespace_labels.admits`), and their stored answers record what it
admitted on a namespace with a default label, at viewer. The view decides each name of a
namespace list, and a namespace or a session only where the gate's admin check of its
namespace refused (`_admin_of_scope_namespace`): an org admin who holds the label of a
namespace that is not restricted, a repository or a collection passes that check through
its own reach, and the check, label step included, is recorded at admin. The view
records a labelled name itself where it is restricted or where its label names a
namespace with a default label of its own: the gate's viewer check of the name at a
repeat asks the restricted gate and takes the same label step as the view. For any other
labelled name it records each namespace the label names, so names that share a label
record its namespaces once. A collection, which an org admin erases without reading it,
records the namespaces its label names in either case, and a join, whose caller may hold
no read of the namespace, records the caller's read of each namespace the label names. A
repeat by a caller who stopped reading a recorded namespace has the call run, and its
handler answers as for a name that does not exist. What this leaves:

- A recorded check of a label namespace also takes that namespace's own default label,
  which the label step leaves out. While the caller does not hold it, each repeat of a
  join runs the join as the same call with no key would: what it answers, and whether it
  files a request or grants a role, depends on the caller's grants and requests and on
  the namespace's rule at the repeat (`namespace_membership._join`). Each repeat of an
  org admin's erasure of a collection so labelled starts another erasure.
- A recorded check also admits a bot's working namespace in its delegated or strict run
  (`working.working_admits`), which the label step does not, so a bot that reads a label
  namespace only that way is served the repeat.
- An org admin's erasure of a namespace or a namespace list also reads the legal holds of
  its scope through the org-wide view (`hold_waits.admin_namespaces`), which records
  viewer on each namespace the token names that the gate admits. An erasure that would
  record more than 32 checks keeps no stored answer, so a keyed retry of it after a lost
  reply starts another erasure. Each namespace counts once among the token's names, the
  labelled names recorded themselves and the namespaces the labels of the other labelled
  names and of the collections name: beside the token's names, eleven collections whose
  labels name three namespaces each, none shared and none the token names, record 33.
- A default label set or changed after the call is asked at the repeat only on a
  recorded namespace.
- An org admin's speaker erasure, whose answer holds the saga's id, `in_progress` and the
  time of the request, records nothing of the labels its view reads.

`grants.accept_invite`, which the link's secret and its maker's standing admit, keeps no
stored answer (`replays=False`): its handler answers every repeat. A dry run of
`knowledge.source.update` answers what its caller may read then, so it keeps none either
(`dry_run_replays=False`), while the op's other calls keep theirs. `knowledge.synthesize`
answers from the documents its caller may read then and keeps none (`replays=False`).
Whatever an op declares, a call that kept the proof of a mirrored copy for the check
before its answer is sent stores no answer, so its repeat runs the handler.
`tracker.source.remove` and `tracker.source.set_mapping` decide a restricted namespace
by their own rule and record it at admin; the repeat's check also asks that the token
names the namespace, so a caller whose token does not name it has the call run. A keyed
retry of `tracker.source.remove` that is not served its stored answer answers
`NOT_A_SOURCE` once the removal landed, and a client reads that as done; a retry of
`tracker.source.set_mapping` writes the same mapping again.
`namespace.register` records at admin the check that admits turning a namespace
restricted. For the owner a first write named, who completes the registration without
the admin check, it is the only one the call makes. A repeat by a caller the restricted
gate does not admit at admin there has the call run, and the handler refuses the update.

The answer of a row-scoped op also records the namespace its handler admitted the caller
on as the one that holds the row, and a repeat of the key is served it only once
`authz.row_in_scope` admits the caller on that namespace at the op's role. A higher role
its handler asked there for the action is one of the recorded checks. Any other repeat
runs its handler as a call with no key. For its own key, a caller the check does not admit is still answered 409
`IDEMPOTENT_CONFLICT` for another body and 503 `IDEMPOTENT_IN_PROGRESS` while the first
call runs, which says that it sent the key before and nothing of the row. An answer
whose handler admitted the caller on no namespace (an answer as for a missing row, the
removal of an org or global blacklist pattern) records that and is served with no
check of a row's namespace. An answer that records no row namespace is not served for a
row-scoped op.

`extraction_policy.get` and `memory.verify` carry a `namespace` field the transport
cannot authorize, because a transport may fill it from the caller's session. Both declare
`skip_namespace_authz=True` and `row_scoped=True`, and the handler authorizes the
namespace:

- `extraction_policy.get` reads its `scope` field, not `namespace`, to tell whether the
  org's row or a namespace's is meant. Its handler authorizes the namespace the scope
  names ([extraction policy](#extraction-policy)) and answers every refused caller with
  the same 403, which is the answer a namespace that does not exist gets.
- `memory.verify` is addressed by `memory_id`, or by `namespace` and `memory_key`, and
  ignores a `namespace` beside a `memory_id`. By key, its handler refuses a caller
  without writer on the named namespace with 403 `FORBIDDEN` before the lookup, the same
  answer whether or not the key exists. By id, it takes the first path above.

`knowledge.source.worker.claim` reads its `namespace` only beside a source's `name`, to
claim that one source, and a transport may fill it from the caller's session. It declares
`skip_namespace_authz=True` and `row_scoped=True`: its handler offers a turn only of a
source assigned to the caller, in a namespace the caller's token writes, so a claim that
names a source of a namespace the caller does not write answers `none`.

`audit.list` and `erasure.list` list rows of every namespace the caller reads, so the
transport has no one namespace to check. Both declare `skip_namespace_authz=True` and
`row_scoped=True`. `audit.list` authorizes a namespace the call names, and both scope the
read that names none. A namespace-scoped token reads the namespaces its claim names that the
gate admits at viewer, and never the org-wide view, whatever its flat roles. A namespace it
cannot read answers as an empty one. `-`, under which a row of no namespace is filed, is no
namespace a claim names, so such a token reads no row filed under it.

An audit row that names a row stored in a derived shadow, or one carrying a removal, holds
that row's label (`row_labels`). `audit.list`, a namespace snapshot's audit tail,
`erasure.export` and the audit chain of `memory.lineage` list it only to a caller whose
label scope admits the label, as a read of the row would, and no answer carries the label.
A label that cannot be read lists the row to nobody, and a scope that cannot be loaded
fails the call
([audit rows of labelled rows](labels.md#audit-rows-of-labelled-rows)). The request
ledger row of a request that wrote, removed or was served such a row keeps no payload
([the request ledger of labelled rows](labels.md#the-request-ledger-of-labelled-rows)).

`credentials.list` and `delegation.list` list rows that each name several namespaces, and
`delegation.revoke` names a consent by its id alone. All three declare
`skip_namespace_authz=True` and `row_scoped=True`. An org admin here is anyone
`authz.org_wide_admin` admits: an org admin of the org, or a platform admin.
`delegation.list` reads the consents of the person a sign-in session names, or every
person's for an org admin, each cut to the caller's org-wide view. `credentials.list` shows
each credential to an org admin of its org through that view, and to anyone else on the
namespaces its row names where `authz.row_in_scope` admits them at admin. Only a platform
admin lists another org's credentials or the `deployment` scope. `delegation.revoke` takes
the second path above: it reads the consent, admits its person, an org admin whose view
reaches a namespace the consent names, or an admin of one of those namespaces
(`authz.row_reach`), and answers anyone else as for an unknown id. None of the three notes
a row's namespace, so a call of one is filed under no namespace and judged by no
namespace's history rules. None of the three keeps a stored answer, so a repeat of a
keyed call is decided again: `delegation.list` is read-only, and `credentials.list` and
`delegation.revoke` declare `replays=False`.

The first-write registration of a namespace follows the transport's namespace check: the
transport registers the namespace it authorized, so an op that skips the check registers
no namespace there.

**Why not 403.** A 403 confirms the id exists in another tenant. "Not found" makes a
foreign row and a missing row look the same.

**CI gates.**

| Test                                                     | Checks                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| -------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `tests/integration/test_cross_principal_leakage.py`      | Seeds canary nonces into one tenant's memories, facts, knowledge, blacklist reasons, grants, erasure requests and session briefs, then calls every read op of the covered groups as another namespace's writer and viewer, as a token scoped to another namespace whose subject holds a grant on the canaries' namespace, and as another org. Any nonce in a response, or a status outside `{200, 403, 404}`, fails. The one exception is by name: the read ops the gate answers a scoped token 400 `IDENTITY_INCOMPLETE` (step 2 of the gate) are listed in the file, held equal to the registry, and must answer that token exactly that. New read ops in a covered group are picked up automatically. A teammate, an admin of the namespace and an organisation-wide viewer also call every read the walk covers, of a team that one person keeps private notes about: no answer says that a note exists, except that `memory.get_by_id` reads the note itself to the viewer, whose token is made for every namespace, and the counts equal those of a team without one. |
| `tests/integration/test_restricted_namespace_leakage.py` | The same for restricted code namespaces.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `tests/unit/test_op_inputs_after_gate.py`                | No input model answers 422 before the gate runs.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `tests/unit/test_op_scope_fields.py`                     | A declaration list it keeps complete: every input field naming another namespace, org or inbox (`namespaces`, `to_namespace`, `inbox`, ...) is listed with the function meant to check it, and that function exists; that the handler calls it is a review matter. The gate checks only `org` and `namespace`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |

The leakage suite keeps a core list of reads it must exercise with a well-formed body: a
core read whose body it cannot build, or that answers 422, fails the suite. Among them are
four reads on the assistant's roster, `namespace.inventory`, `namespace.audit`,
`mentor.brief` and `facts.path`, and `curator.status`, which the Review queue's Curator
tab reads. Each of the five has a positive control: an administrator of the seeded
namespace reads the writing agent, the sampled key, the fact reported as harmful and the
middle entity of a path, through the body the suite sends as another tenant, so an empty
answer never passes. `curator.` is a covered group: `curator.status` needs the admin role,
so it is not a read-only op, and the group is what brings it into the walk.

### Operations whose handler checks the namespaces

Some ops name a namespace the gate cannot check: a copy names two, and the membership,
registration and collection ops name one the caller may not hold yet. They declare
`skip_namespace_authz=True` and `deployment_scoped=True`. A flat token passes the gate on
its own role, and a namespace-scoped token on its best namespace role in its own org.
The handler then decides. A token with a role map (`ns_roles`) is its own ceiling: the
handler acts for it only on a namespace its map reaches, and a grant its subject holds
widens none of it. `code.repo.add_branch` passes the gate on the entry it names, and its
handler checks the branch's new namespace the same way.

| Op                                                                                     | What a namespace-scoped token needs                                                                                                                                                                                                                       |
| -------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `memory.copy_to`                                                                       | viewer on the source and writer on the target                                                                                                                                                                                                             |
| `memory.cross_promote`                                                                 | admin on the source and on the target                                                                                                                                                                                                                     |
| `namespace.register`                                                                   | admin on a registered namespace; writer to complete, as its owner, a namespace a first write registered, by a call that sends neither `attribution_opt_out_add` nor `attribution_opt_out_remove`; writer on a new name, which the map must therefore name |
| `namespace.restore`                                                                    | admin on a registered target; writer on a new one                                                                                                                                                                                                         |
| `collection.create`                                                                    | writer on the new collection's name, by its map and write claim; writer on the parent it names                                                                                                                                                            |
| `code.repo.add_branch`                                                                 | admin on the entry; writer on the branch's new namespace, which the map must name                                                                                                                                                                         |
| `namespace.join`, `namespace.leave`, `namespace.cancel_request`, `namespace.mark_seen` | a role of any rank in the map on the namespace                                                                                                                                                                                                            |

The copy and registration roles are the gate's own check (`authz.row_in_scope`): the map
entry, the token's write claim (`ns_write`) for writer and above, the cap its subject's
grant row there puts on the claim, and for a delegated token its creator's live grant,
which no one holds on a new name. `collection.create` reads the map and the write claim
for the new name: a collection is reached only through its grants, so the gate's check
refuses every name nobody holds a grant on yet. The membership ops read the map alone.
They change the subject's own membership there, its grant rows or, for `mark_seen`, its
`loom.namespace_visits` row, and a pending request caps a claim there at no access while
the token must still be able to withdraw it.

A refusal is 403 `AUTH_INSUFFICIENT`, the answer a caller without the role gets, and
none of them tells whether the namespace exists. The copies refuse before they read a
memory, the membership ops before they read the namespace's directory row, and
`collection.create` before it reads the name's rows. A registered namespace the map names
no role on is refused before its classification is read, so a restricted one answers as
a standard one does. A new name or a new restore target the map does not reach is refused
with the answer to a name already in use, before the single sign-on reservation of
`u-<local>-<8 hex>` names is checked, so none of the three can be told apart, nor a free
reserved name from a registered one. A token without a map but with a write claim is held
to it the same way: `namespace.register` and `namespace.restore` take a new name only
inside the claim, as `collection.create` does. So do `code.repo.add` and
`tracker.source.add`, which make namespaces and name none for the gate, and
`code.repo.add_branch` for the branch's new namespace: each refuses a name outside the
token's reach with 403 `AUTH_INSUFFICIENT`, or, for an extra branch of `code.repo.add`,
lists it in `skipped` with the reason that the token does not write it, before it checks
whether the name is taken, so a free name and a taken one get the same answer. A join
writes a grant for the token's subject and leaves the token as it was: its map stays its
ceiling.

### Presence across namespaces

`run.active` and `run.intent` are the reads that cross namespaces by repository: they
answer a run of a namespace the caller does not read when its person chose presence and
`run_presence_scope` is not `off`. The audience is the grant on the repository's trunk
code namespace (`row_reach` at admin for a maintainer, at viewer for a reader), asked
once per request. A maintainer reads the run's presence fields, allow-listed in
`server/tasks/domain/run_visibility.py`; another reader of the code index reads an
overlap naming only its own path or symbol, or the run's presence under
`run_presence_scope=readers`; anyone else reads nothing, not even a count. A run of a
[restricted namespace](#restricted-namespaces) is shown to no one who cannot read the
namespace, and an unverifiable grant, an unreadable classification or an unread code
registry shows nothing ([who sees a run](run-coordination.md#who-sees-a-run)).

### Confirming a marked section

A confirm (`knowledge.update_metadata` `confirm`) closes a stale mark in the caller's
name, so it needs more than writer on the document's namespace: the caller must read
every repository of the mark's open parts (`authz.row_reach` with viewer on each trunk
code namespace). A refusal answers 403 `cannot_read_change` and names no repository; a
repository the registry does not know answers the same, so the refusal tells nothing of
a repository the caller cannot see. A grant that could not be read answers 503 and writes
nothing: an unverified refusal is never taken as a grant. An agent must say why in
`note`.

The close records the actor (`provenance.acting_actor`), its kind and the client
channel. The channel is a label for people reading history, never an authority, and the
transport decides it before the request does: `invocation.call_transport()` reads the
binding `http_call` and `mcp_call` make around each call, so every MCP call records
`mcp` whatever its `client_channel` states (the field is hidden from MCP tools), a call
outside any request records `worker`, and only an HTTP call's stated `dashboard`, `cli`,
`cli_unattended` or `http` is recorded as sent.

### Team vocabulary code refs

An ontology entry's code refs point into repositories, and the readers of a namespace
need not read every repository its admins do. `namespace.list_ontology` names only the
refs in repositories the caller can read (`readable_repository` per repository, the
code namespace's viewer grant) and counts the others in `code_refs_hidden`. A grant that
could not be read, or a repository registry that could not be read, counts the ref as
hidden. A register resolves each sent ref against a repository the caller can read, and
appends the stored refs the caller cannot read to what it stores, so a write neither
names nor drops them. A refusal names no repository the caller cannot read: an
unreadable repository answers `ref_repository_unknown` with the words of an unknown one,
and a ref that names no repository lists only the namespace's repositories the caller
can read. A ref refusal quotes what the ref sent, which the call ledger's copy of the
message removes, so a remote's credential typed into a ref stays out of the ledger. The
audit records a digest of the refs, never a path
([team vocabulary](team-vocabulary.md#isolation)).

The follow state of each ref is served on the same terms. A ref's state, what changed
and its last confirmation are served only for a repository the caller can read; a stale
ref in another sets `stale_hidden` and nothing else, and a confirm of an entry with
such a ref is refused, so no admin settles a change they cannot read. `unresolved` is
served to an admin of the namespace alone; a viewer reads such a ref as `current`. The
worklist's `stale_term` entry names the term, never a repository, path or symbol. The
follow and reconcile passes resolve a stored ref with no caller (`resolve_stored`, which
checks only that the repository is configured): they write the row of a ref an admin
stored after the register's grant check, and answer no one with it.

### Session reach

Every raw turn records its writer: a `loom.conversations` row, its `loom.conversation_embeddings`
row and a `loom.memory_evidence` row carry `writer`, set to `session_owner()`
(`server/memory/app/provenance.py`). That is `human:<subject>` for the person behind the
credential (`person_behind`), else the token's own actor (`process:sa:...`). A deferred
extraction stores the owner when it is queued and stamps it on replay. A row with no writer
(`''`, written before writers were recorded or by the previous build) is nobody's.

`conversation.search`, `conversation.search_saved_messages` (both legs), `conversation.get`,
`conversation.list`, `conversation.threads` and `memory.recall` read inside the caller's
session reach (`server/knowledge/app/session_reach.py`):

- In a namespace that is the caller's own, or whose Record conversations switch is on, the
  caller reads every session.
- Elsewhere the caller reads only turns whose `writer` is in its writer list, and never a turn
  with no writer.
- A turn older than its namespace's retention window (the namespace's days, else the org's,
  else the deployment's) is left out of search before the sweep removes it.
- A thread is listed, counted and opened only from its turns in reach. Its thread row records
  no writer, and the titler writes its title from the opening turns, so where the caller reads
  only their own sessions `conversation.get` answers a thread with none of their turns as
  missing rather than serve its title.
- `memory.provenance` reports a conversation live (`thread_exists`, with its title), and
  `memory.proposals` calls a conversation source readable, only from the thread's turns in
  reach (`knowledge.app.conversations.readable_threads`). A namespace directory or thread
  read that fails makes no thread live instead of refusing the read: `memory.provenance`
  names `thread_unread` in `degraded`, and `memory.proposals` leaves the source with no
  state.
- `memory.evidence` links an item to its session and turn only from turns in reach
  (`knowledge.app.conversations.readable_turns`). A namespace directory or a turn read that
  fails links nothing instead of refusing the read.

`conversation.delete` (writer role) applies the same writer list to whole sessions
(`delete_verdict`, `server/knowledge/domain/session_reach.py`). It reads every writer of
the session, its recorded, embedded and kept turns, live or deleted, in one statement
(`session_lexical.session_writers`): retention expires a turn's row but not its embedding,
which keeps part of the turn's text. An admin of the namespace may delete any session. Any
other caller may delete only a session whose writers are all in its list. A caller who
wrote none of it is answered 404, as for a missing session, so the answer never confirms
that someone else's session exists. One who wrote part of it gets 403, whose message names
no other writer, since a row with no writer or another writer's row needs an admin. Search
hits and `conversation.get` answer `deletable` by the same rule.

The writer list is `session_owner()` alone for a token, so a token never reads its creator's
or a sibling token's sessions. For a person it adds the unrevoked tokens the person made that
read through the person's grants (`inherit_creator_grants`), read from
`loom.service_accounts` and cached for the revocation refresh interval. Those tokens already
read whatever the person reads. A registry that cannot be read leaves the person alone in the
list, which shows fewer sessions, never more. A namespace directory that cannot be read
refuses the read with 503.

**Own.** `caller_owns` (`server/auth/own_namespace.py`) decides whether a namespace is the
caller's own. It is own when the person behind the credential is its `owner_email` and the
namespace is a personal one (`personal-`, `u-`, `col-me-`) or is named after its owner (self
sign-up and single sign-on accounts, a claimed agent sign-up). An agent sign-up's own service
account owns its namespace. With sign-in off every namespace is own. A registry that cannot be
read is not own, and neither is a soft-deleted namespace. `namespace.get` answers `own`, and
`own_with_personal_token` when the namespace is not own but the person who made this token, or
whom a default `loom mint-token` token names, owns it: a "My coding agent" token would be own
there. It grants nothing.
`server.identity.app.namespace.namespace_is_own` reads the directory row for a caller that
holds only the name.

**The recording switch.** `conversation.set_logging` needs writer at the gate; its handler
(`check_may_set_logging`, `server/identity/app/conversation_logging.py`) admits an admin of
the namespace, or a caller for whom it is own (`caller_owns`), so a person turns recording
on or off in their own namespace with a "My coding agent" token. A soft-deleted or
unregistered namespace is nobody's own. Everyone else gets a 403: a token whose maker owns
the namespace but which is not that person (`creator_owns`) is told it needs a "My coding
agent" token, and anyone else that only an admin of the namespace can. A `loom mint-token
--subject <person>` token holds that person's grants, so where she is an admin it passes as
one. In a shared namespace the switch stays its admins', since turning it on lets every
member read every session.

**Why not the `creator` claim.** Every delegated token carries `creator`, including an org
admin's shared CI token and a narrow token a person hands to a tool. Reading as the creator
would give each of them the creator's private sessions. The signed `reads_as_creator` claim
is the one statement that a token is the person.

### Authority kept past a request

A consent to a copy rule's schedule keeps no token. Whether the rule may run for its owner
with nobody present is decided again each time it is asked, from the owner's grants, the
revocation list and the directory. Claims are built for the owner with no namespace and no
role, so nothing a token carries admits them: a grant does, or the rule that opens an
org-readable repository to its org, and `authz.claims_reach` runs on them the caller's own
check a request takes: there is one law, and no second copy of it. A registered source's
approval is checked the same way (`server/auth/source_registration.py`). A restricted
namespace is refused before any grant is read, since no token names it, and a read that
fails refuses without naming a cause
([the owner's standing](copy-rules.md#the-owners-standing)).

### Restricted namespaces

A namespace classified `restricted` (in `loom.namespaces` or its repository entry; either
restricts) uses `_check_restricted` in `server/auth/authz.py`. Except for the repository
read authority below, a call passes only when all of these hold:

- the token's org is the namespace's (`*` does not count);
- the token names the namespace literally, or is its person's own sign-in, which counts as
  naming it (below);
- the token's own role reaches the op's, a delegated token's (one with a `creator`,
  which a strict trusted caller acting for a person also carries) counting as `writer` at
  most (`restricted_own_role`), so no such token administers a restricted namespace; a
  trusted caller that is not strict, acting for a person (`X-Loom-On-Behalf-Of`), gets no
  creator from the header and keeps the role its operator gave it, so it administers
  there where that role is `admin` and the person holds a direct admin grant;
- a live direct grant for the token's own subject reaches it (a service account does not
  inherit its creator's grant).

The cap on a delegated token's own role keeps it within what the person's sign-in holds
there without an admin's office, `writer` at most, whatever role it was given: a bot's
token under a group consent carries the bot's role, which an operator may have set to
`admin`, and a consent recorded at `admin` while the namespace was standard keeps that
role once it is restricted. The gate applies it, so no recorded role or claim widens
it, and the listings that report a delegated token's role on a namespace
(`delegated_role`, and the gate itself for `grants.pending_for_me` and
`namespace.list_mine`) apply the same cap. An admin of a restricted namespace decides
there from a token with no creator: an org or platform admin's sign-in, or a token an
operator mints in their name.

A token that wields `platform_admin` reads every repository that
`NamespaceDirectory.code_entry` recognizes in the current configuration or registry
snapshot. This includes restricted, approval and closed repositories across the orgs the
deployment holds. A scoped or delegated token, an impersonated subject and a third-party
client's session hold no such authority, even when their flat roles contain
`platform_admin` ([who wields the role](#who-wields-platform_admin)). Namespace `admin`
and `org_admin` confer none either. A name beginning with `code-` is no
repository without a repository entry: it is an ordinary namespace
([the gate](#the-gate), step 8).

Repository indexes are deployment reference data, so platform administrators need a read
authority independent of repository membership. Requiring a separate claim and direct
grant for each repository would make this authority depend on token refreshes and grant
provisioning. The exception is limited to viewer reads: writes, refreshes, registration
and grant management keep the claim and grant checks, and a restricted namespace that is
not a repository keeps the four checks above. Collection and mirror boundaries run
before repository admission; a repository read does not expose its document mirrors or
internal data.

The member-write fallback checks the ordinary read rules without the platform read
exception, then the token's own write ceiling and write claim (`delegation.write_ceiling`):
a scoped token's role map names the repository, a delegated token's claim covers it, and
`ns_write`, on any token that has one, holds it. A live viewer grant alone cannot widen a
token's restricted write scope.

Classification must remain available, `restricted_serve=false` refuses restricted reads
even for platform administrators, and tenancy and token verification still run first.
Revoked or unverifiable credentials gain no authority. HTTP, MCP, row-scoped checks and
repository listings share this decision through `check_authorized`. The listing returns
actual heads and counts only after that gate admits the read. Restricted-access audit
behavior also applies to platform administrators. No schema or stored-grant migration is
needed. Auth-off behavior is unchanged.

No org-readable rule or `visibility=public` bypasses the restricted gate, and `org_admin`
passes it only for the ops that administer access
([access administration](#what-an-org-admin-reaches)). If the classification cannot be
read and no snapshot may stand in for it, access is denied.

The gate reads the directory rows' classification from a snapshot of the org's restricted
rows that each process holds (`server/identity/app/namespace_classification.py`) and
reads again once it is 30 s old (`_TTL_S`). The process that restricts a namespace adds
it to its own snapshot at once (`note_restricted`), and to the snapshot that each of its
reads under way keeps, since such a read may return the rows from before the write. Every
other process enforces it once a read it began after the write has answered, and it
begins one at the first call that finds its snapshot 30 s old: within 30 s while that
read answers within 5 s. On ClickHouse the read belongs to the process and is shared by
the org's calls: a call waits for it only while it is under 5 s old, whichever call
started it, and is then answered from the last snapshot until the read ends. While a read
is under way, as after one that failed, a call is answered from the last snapshot only
while the read that filled it began under `LOOM_JWT_REVOCATION_MAX_STALE_SECONDS` ago
(600 s), the bound a token check lives with while the revocation list cannot be read.
Past that a call waits for the read, and a read that fails raises
`ClassificationUnavailable`, as in a process that holds no snapshot: every call on a
namespace of the org that the restricted check decides (any but a collection) is refused,
a direct grant's holder included, in the words of any other refusal, and counted as the
server's failure. So a namespace restricted after the snapshot was read stays unenforced,
on a process whose reads of the classification fail or take longer than 5 s, for at most
that long. Under the Postgres authority the snapshot is read from the registry's head and
patched by name from its notices, under the same limit
([cache generations](storage-layout.md#cache-generations)).

A caller who may not read a restricted namespace is answered as for a name that does not
exist:

- The gate refuses a token whose claim does not cover it in the words a name that does not
  exist gets (`authz._unnamed_message`: the uncovered claim's, a scoped token's or a
  delegated token's). One whose claim covers it, by name or `*`, and a sign-in whose person
  holds a grant there get the generic "cannot access". An org admin's own token of the org
  gets the generic words, then that the namespace is restricted and the way in it has: a
  role it gives itself with `grants.create` where it holds none there
  (`authz.ORG_ADMIN_GRANTS_ITSELF`), raising its grant with `grants.create` where that grant
  is what refuses (`authz.ORG_ADMIN_RAISES_GRANT`, and `authz.ORG_ADMIN_RAISES_TO_ADMIN` for
  a sign-in on a soft-deleted namespace), or the tokens that reach a grant this one does not
  (`authz.ORG_ADMIN_OTHER_TOKENS_REACH`). Where the token reaches its grant and its own
  claim or role refuses, the generic words stand alone.
- The listings (`code.repos`, `namespace.browse`) leave it out unless it is a repository
  whose rule resolves to approval (`join_policy.listed_when_restricted`). `code.repos`
  also lists it to a caller who holds a grant or a request there, when its directory row
  is active, and `namespace.join` answers such a caller too; to anyone else the join
  answers it as a missing name.
- `namespace.list` leaves it out for each caller the gate refuses at viewer, a repository
  whose rule resolves to approval included: no page lists it and no filter matches it.
  When the restricted set cannot be read it lists no namespace, and `degraded` names
  `identity: restricted_unread`.
- `admin.users` leaves the namespace's memberships out of its listing and its counts
  (its grants, its requests and its owner row), and answers a call that names it as a
  call that names a namespace with no members.
- The platform-admin diagnostics that name a namespace, an agent or a request
  (`/v1/admin/events.tail`, `budget.violations`, `consumers`, and `fleet.cost` grouped
  by namespace or agent) leave the namespace's rows out in their statements for each
  caller the gate refuses at viewer, before a group, a sum or a limit, and `events.tail`
  naming it answers as for a namespace with no events. A number keyed by nothing inside
  a namespace is whole: `fleet.cost` grouped by org and the counts of `audit.summary`
  include its rows, while `audit.summary` naming it counts none of them. When the
  restricted set of an org they read cannot be read, the reads that leave rows out, and
  `audit.summary` naming a namespace, answer 503; `fleet.cost` grouped by org and
  `audit.summary` naming no namespace do not ask for it.
- Over MCP, a code or tracker tool naming it, or a near name the screen would resolve to
  it, gets the answer and the suggestions a missing name gets (`UNKNOWN_NAMESPACE`, or
  for a code read an answer that is no error), and a code read that names no namespace
  from a checkout of it is answered as one from a checkout Loom does not index. The near
  name resolves past it (`namespace_membership.kept_from`), as a `<repository>@<branch>`
  spelling does on either transport (`namespace_resolve.resolve_branch`). It is kept as
  `code.repos` keeps it: unless its directory row is active and its rule resolves to
  approval or the caller holds a grant or a request there. The screen reads the directory
  row and the caller's rows only for a configured name the gate refused and the
  classification restricts or the snapshot lists as closed, and for every such name while
  the classification cannot be read. A namespace is passed over only on reads that all
  ran, and a branch spelling reads for it only where another repository could take the
  name. So while the gate's check or one of these reads fails, a name or branch spelling
  that another configured repository could take, readable or not, is refused and counted
  as the server's, instead of answered as it would be without the hidden namespace. A code
  read that names no namespace keeps the answer of a checkout Loom does not index, and is
  counted as the server's.
- A refusal suggests a restricted namespace only to a token whose claim names it, a
  tracker namespace being restricted by its source's flag or by its directory row, and
  the checkout's code scope (the client's `X-Loom-Code-Scope` header) only when it is a
  namespace the refusal may suggest. A code read's answer, which is no refusal, may also
  offer the connection's own repository to a caller who is told of it.
- `memory.provenance` serves the namespace, id and key a copy was made from only to a
  caller who reads that namespace at viewer, and `memory.proposals` (a stated memory's
  source) and `knowledge.citations.check` answer a reference into a namespace the caller
  does not read as one that does not exist, and so does `knowledge.get` for an item of
  `items` in another namespace than the call's. The four ask one check
  (`restricted_access.reads_named_namespace`), and a restricted namespace that passes
  writes its own `namespace.restricted_access` row. A row's `source_trace` is its
  writer's own text and is served as written, so the dashboard's **Propose to
  namespace…** states its source only when that namespace reads as `standard`.
- A copy's source namespace is named by the same rule, whether it is restricted or not,
  with each distinct source checked once per answer
  (`restricted_access.named_namespaces`): `memory.copy_rule.list`'s `from_namespace`,
  `memory.proposals`' `copied_from`, a service account's `memory.copy_rule.run` answer,
  the `from_namespace` (and a cross-promotion's `from_memory_id`) of the
  `memory.copy_rule.run`, `memory.copy_rule.set`, `memory.copy_to` and
  `memory.cross_promote` audit rows that `audit.list`, `erasure.export` and a snapshot's
  audit tail answer, the source those calls' ledger rows keep (`from_namespace`, and a
  run's `out_from_namespace`), and the original's namespace a `skill.fork` ledger row
  keeps, that `erasure.export` answers, and the lineage of a `namespace.snapshot` row. Any
  other caller gets the name blank, so a blank does not tell whether the source is
  restricted, and a check that fails withholds the name and marks the request. A preview
  or run refused for the source says the caller cannot read the rule's source and does not
  name it.

A token whose claim covers every name (`*`), or names the namespace, is admitted to a name
that does not exist, so for it the refusal itself sets a restricted namespace apart, and
so can the note above.

A repository's [linked tracker](../features/tracker/overview.md#linking-a-tracker-to-a-repository)
is gated again for each caller (`binding.authorized_tracker_namespace`), so a restricted
tracker linked to a public repository adds nothing to a `code.search` history, a
`code.ask` answer or a `memory.ask` record answer for a caller the gate refuses. A
history of numbered items is read this way, the tracker's records or none by who asked,
so neither cache that every reader of the repository shares keeps one: `code.search`
does not store in its memo a search whose history looked up numbered items, and
`code.ask` does not keep in its answer cache an answer built on such a history, nor an
abstain on one, which would be served to a caller whose grant reads the record that
answers the question. This holds for a repository with no linked tracker too, since one
call cannot tell that none is linked: each replica reads the links from a snapshot up to
`code_repos_refresh_seconds` old, kept when a refresh fails (`binding.refresh_overrides`),
so a repository linked with `code.repo.set_source` on one replica reads as unlinked on
another until it refreshes. The memo's version (`search_memo.MEMO_VERSION`) and the
answer cache's policy (`answers_entry._ANSWER_POLICY`) are in their keys and change with
these rules, so a row or an entry an earlier build stored is not served.

The bot registry is not a listing of what a namespace holds. `/v1/admin/bots.list`, for a
token that wields `platform_admin`, shows the bots of the orgs that admit the caller, and
`loom bot list`, for an operator on the host, the bots of every org. These two show a
bot's registration whole: each namespace and role it is registered with, a restricted
namespace's included. Where `admin.users` leaves a restricted namespace's memberships
out, the registration is shown whole because it is the operator's configuration and not
membership: only those two callers register one, and they replace or disable a bot from
what the listing shows. For an org admin, `/v1/admin/bots.list` lists its own org's bots
with each role cut to the org admin's org-wide view, with no mark of what is left out, so
its page is the page of an org in which the bot holds nothing outside that view. The
sources that map a bot's identity labels and its use are cut to the reader's view for
every reader, a platform admin included. The dashboard reads a bot's delegations from
`delegation.list` (scope `org`), which cuts them the same way. A namespace's release
removes the namespace from every bot registered on it, a disabled one included, and
changes neither a bot's state nor the `updated_by` that `/v1/admin/bots.list` answers for
it, which a registration, a replace or a disable sets to the operator who made it. A
registration on a restricted namespace admits no bot. A bot's token names the namespace
with the registered role; an agent's token names it with the higher of that role and the
agent's own grant, which counts as writer at most. The gate still asks for a live direct
grant on the token's own subject, which an admin of the namespace gives: `sa:<name>` for a
bot, and `sa:<name>:<agent>` for an agent of a trust, which a grant on the trust's
`sa:<name>` does not reach. The listing shows no grant and no content: only the names of
the sources that map the bot's labels, and its request count and cost, both cut to the
reader's view.

A bot's row also holds its flags (`server/auth/bot_flags.py`), each "no flag" by default.
The narrowing flags (`read_only`, `grants_only` with its `grants_only_max_role`,
`acting_for: strict`, `require_audience`) are copied into the bot's tokens as the
`bot_flags` claim, and only when one is set, so an unflagged bot's token carries no new
claim. The row-only attributes (`delegation`, `public_client`, `client_id_url`,
`redirect_uris`, `reads_as`, `audience_groups`) never enter a token: a build that does not
know a key or value of the `bot_flags` claim refuses the token, so the claim names only what
every serving build reads.
A build serves a flag only where it enforces it, so a replica never serves a bot wider
than its flags. This build enforces all four flags:

- `read_only`: every role the bot's token names is read at viewer, its agent's own
  namespace's too, whichever build minted the token (`jwt.verify_token`), so every call
  that needs writer or above is refused, and the repository member rule, which lets a
  viewer member write their own team rules, admits no read-only token (`member_writes`).
  A call open to a viewer that records something, such as a seen-marker or a removal
  request, is still served.
- `grants_only`: before anything is read or provisioned for the call, the bot's content
  read is refused in the words of a namespace that does not exist, with no reason, join
  hint or next step that would tell the two apart; `grants.list`, `grants.resolve`,
  `grants.create` and `grants.revoke` are served, and every other op, the person erasure's
  preview, request and export included, and any route outside the op endpoint, 403
  `grants_only`. Two routes stay open to it: `/v1/whoami`, which describes the token
  alone, and `/v1/health`, which gives it the view a caller without a token gets. The bot
  grants and revokes for persons only (an account under any spelling, or `user:<id>`),
  never above `grants_only_max_role`, and never takes or writes over a grant wider than
  that: the live row is checked again under the grant's claim.
- `acting_for: strict`: a trusted caller acting for a person (`X-Loom-On-Behalf-Of`) reads
  and writes as a token that person delegated, bounded by the bot's own roles: each call
  needs the bot's role and the person's live grant there, so a revoked grant ends it at
  the next grant read. The token is `ceiling_bound`: a repository, the org-readable ones
  included, is reached only inside the bot's roles and is refused with no join hint, so
  one outside them answers as a missing one; an org-readable one inside them is read with
  no grant, as anyone in the org reads it; mirrors read as nobody, since the call acts
  for another subject. A strict caller's own delegated token cannot act for anyone.
- `require_audience`: every call that answers content, a write such as `memory.set`
  included, names who will read the answer, by the `audience` argument, the
  `X-Loom-Audience` header or a token bound to an audience, and is served only what both
  the bot and that audience may read. One that names none is refused 400
  `VALIDATION_FAILED`, reason `audience_required`, before anything is read, over HTTP and
  MCP alike, `GET /v1/knowledge.download` included. The watch stream serves task content
  and takes no audience, so it refuses the bot's token 403 `audience_unsupported`.
  `assistant.ask` and the chat route answer the bot 400 `audience_required` without an
  audience, and with one answer for it ([answer sets](answer-sets.md#audiences)). Routes
  that answer no content, such as uploads and `/v1/me/*`, serve it, and MCP's startup
  instructions, prompts and resources serve it without its profile, which is read for the
  bot alone.
  `audience_required` and `audience_unsupported` count in `loom.auth.refusals`. A
  platform-admin bot takes no such flag, since the admin routes take no audience.

It refuses a claim key or value it cannot read when the token is authenticated: 503
`AUTH_UNAVAILABLE`, reason `bot_flags_pending`, `Retry-After: 30`, on every surface, which a
replica that enforces the flag serves. A narrowing flag is set only once every replica in
`loom.instances` runs the bot flag gate migration (`ops.capabilities` and `/v1/whoami`
report `bot_flags: enforced`), and `require_audience` only once every replica runs its own
later gate migration (`bot_flags.REQUIRE_AUDIENCE_MIGRATION`): before, `bots.create` and
`loom bot create` refuse it, since an earlier replica would serve the bot's token wider
than its flags or refuse it. A replace is the one way to change a bot's flags; it ends the bot's
earlier tokens, delegation tokens included, and is refused when it would drop a flag or
row attribute the bot carries unless it names it again or clears the flags
(`clear_flags`).

A person's own sign-in reaches each restricted namespace of its org they hold a live direct
grant on, without naming it (`AuthorizationClaims.own_sign_in`): the dashboard's token (its
`cl` claim) or a token of a sign-in session (`sid`: `loom login`, the dashboard, or a client
the person signed in to through OAuth, such as an MCP client), with no `ns_roles`,
`ns_write`, impersonation, creator or parents. The gate counts it as naming the namespace,
and as writable there; its own role and the live direct grant then decide as for any token.
So a grant made after the sign-in reaches from it once the grant cache hears the grant (at
once on the process that wrote it, on the others within `acl_watermark_poll_seconds`: see
[tokens](#tokens)), and a revoked one ends it. The sign-in itself names only the person's
own namespaces, so no name on a 365-day token outlives a grant. A third-party client's
session counts as Loom's own do, since it reads with the person's grants: what stays out of
it is platform and org admin reach over other people's namespaces (`principal_own`). A
minted, scoped, delegated or impersonated token still has to name the namespace. A sign-in
whose person holds a grant there is refused in the generic "cannot access", one with none in
the words a missing name gets.

The gate reads where the person holds a live grant from their cached grant map
(`grant_cache.grant_map`), so a fan-out or listing that asks it about every restricted
namespace of the org reads no grant where they hold none; where the map holds a live one and
the caller passed no map, it reads that grant again as for a token that names the namespace.
While the grant map cannot be read, a sign-in is refused on every restricted namespace it
does not name, as the server's failure.

On a soft-deleted restricted namespace a sign-in counts only where the grant is `admin`: its
admins decide whether it comes back, and its readers and writers reach it only through a
token that names it. The gate reads that from the namespace-kind directory
(`NamespaceDirectory.is_deleted`), and refuses while it cannot be read. Every op that brings
a soft-deleted namespace back (`namespace.register` with `active: true`, `code.repo.add`,
`code.repo.add_branch`, `tracker.source.add`) asks this gate at admin, so of those sign-ins
an org admin's or platform admin's can; a `writer` sign-in's own role stays below admin
there, as on a live restricted namespace, and a delegated token never holds a grant above
`writer` on one (`token_grants.restricted_grant_role`). A call reaches a soft-deleted
namespace only by addressing it: no `all_mine` fan-out or `tracker.duplicate_check` sweep
reads one, no call that names none lands in one (the default namespace,
`memory.instructions_sync` without namespaces, an op addressed by a memory id alone), and
`namespace.list_mine` does not list one, so once that list answers the dashboard neither
offers it nor lands on it unless a link names it. Its admin can review it and bring it back
without its memories reaching an agent's recall. Those fan-outs and listings read the
namespace-kind directory (`namespace_kinds.deleted`), which fails open there: while it
cannot be read and no snapshot is cached, nothing counts as deleted. An op addressed by a
memory id alone reads it failing closed
([row-scoped operations](#row-scoped-operations)): a holder kept on a guess could be a
deleted namespace, which only a call that names it reads, so while the read fails the id
answers as a missing one and the request counts as the server's failure. A delete or a
claim release reaches the server process that served it at once and every other process
within 30 seconds, as a namespace that `namespace.register` or `namespace.restore` brings
back or soft-deletes does.
`code.search`'s tie-break still reads the file paths of the caller's recent memories in
every namespace they may read.

The org-admin routes that change who administers a namespace (`/v1/admin/namespace.adopt`,
`/v1/admin/claim_release`) admit on a restricted namespace an org admin's own token of the
org, which administers access there ([access administration](#what-an-org-admin-reaches)),
and anyone else only where the restricted gate admits them at admin (a token naming the
namespace and a direct admin grant). The rest get `NAMESPACE_NOT_FOUND`. So an org admin
adopts an orphaned restricted namespace, or a restricted repository no one holds a grant
on. A request there with no admin waits on the org's admins, whom `grants.pending_for_me`
lists it to ([sharing](sharing.md#invitations)).
`namespace.adopt` gives the same answer for a name with no directory row and for a
namespace whose classification cannot be read (counted as restricted, as release counts
it), so none of the three can be told apart.

A tracker source's admin ops (`tracker.source.set_mapping`, `rotate` and `remove`) need
admin on every namespace of the source, since each changes what all of them read;
`inspect` by name needs one, even on a source that also feeds a restricted namespace:
it lists the tables, columns and row counts the source's one credential reads, which an
admin of any of its namespaces already relies on, and returns no record. They decide a
restricted namespace of the source by these rules but one: the token need not name the
namespace, since the registrant's token is minted before the namespace exists. So a
flat token with no creator admits there, a token with a role map only where the map holds
the namespace, and a delegated token never administers one (`authz.restricted_own_role`).
A write claim (`ns_write`) that leaves it out refuses (`write_ceiling`), and a trusted
caller acting for a person (`X-Loom-On-Behalf-Of`) keeps the naming rule, since it carries
its own claims. A namespace the source registered as restricted counts as one until its
directory row is written; the row then decides, as it does for every read. The token's own
role there still caps the grant, so a dashboard session of anyone but an org or platform
admin (a `writer` token) cannot change or retire a private tracker even though its person
holds the admin grant: that takes a token with the `admin` role, which an operator mints
with `loom mint-token --roles admin`
([tracker sources](../features/tracker/record-contract.md#adding-a-tracker-source)).

Every request admitted to the restricted namespace it names, through an op or a raw route,
writes a `namespace.restricted_access` audit row; an inbox watch writes it for the inbox's
owner namespace, the MCP primer (audit `op` `mcp.primer`) for the default namespace whose
profile it renders, and a delegated token mint one for each restricted namespace it grants
the new token (naming it as `granted_to`). The calls addressed by a row's id that
[tokens and grants](../guides/tokens-and-grants.md#restricted-namespaces-classificationrestricted)
lists write it for the namespace that holds the row, once their handler has admitted the
caller there, and so do the calls it lists whose namespace only their handler checks; a
call answered as for an id no namespace holds writes none. A call by a row's id answered
from a stored idempotent result writes it for the namespace that result records, once the
caller is admitted there, and so does `memory.verify` by key answered from a stored
result. A stored result of any other op runs no handler and writes none from a handler's
check; the checks it records are asked again and write none.
Code search traces keep only the query digest. Neither the audit row nor the digest-only
trace can be switched off.

| Setting                        | Default | Effect                                                            |
| ------------------------------ | ------- | ----------------------------------------------------------------- |
| `LOOM_RESTRICTED_SERVE`        | `true`  | `false` refuses every restricted read while ingest continues.     |
| `LOOM_RESTRICTED_AUDIT_INLINE` | `true`  | `false` writes the audit row beside the answer (a kill loses it). |

### The review rule

The namespace's `writer_proposals` column defaults to the empty string. Any nonempty
value requires proposals from writers and agents. This extends review to a signed-in
person with a writer grant and to an agent using a person's token. Only a direct admin
call (`reviewers.own_admin_call`) can add or revise a shared fact without review. The
server checks the caller's role in each destination namespace. Neither the author of
a row nor a job's recorded actor conveys this permission. A review permit still names
the exact version and content that the reviewer accepted. A signed-in admin can change
this setting on their own call, which records `namespace.writer_proposals`. A turn-on
requires every live server to enforce it. It leaves the separate rule for who can
review their own work unchanged.

A namespace's `review_policy` (`loom.namespaces.review_policy`: `''` is off, `independent`
is on, and any other stored value reads as on) refuses new shared memory from a writer
who is not a person. It is enforced in the admission every memory commit passes
(`server/memory/domain/admission.py::admit`, called by `checked_write` under ClickHouse
and by `commit_versions` under the Postgres memory authority) and, for an op the
admission does not hold, before that op's first write
(`server/memory/app/review_routes.py::refuse_non_person`): a promotion to the shared
tier and a guide save write no memory row, the settlement of a conflict keeps the text
its rows serve, and a rollback, a restore into a namespace that exists and a
consolidation would be refused after part of their work. Every op that is not read-only
is named in `review_policy.ROUTES` or `review_policy.NO_SHARED_CONTENT`, and
`tests/unit/test_review_policy_routes.py` fails for one that is not.

- **The writer** is the request's (`provenance.writer_actor`): the token's actor, else
  the actor of the running job. Only an actor that begins `human:` is a person; a
  service account, a pipeline, a command, a call with no identity and a process whose
  writer seam is not wired are not. No body field and no stored column is read.
- **The check** (`review_policy.enforce_policy`) judges each row the whole namespace
  would be served. It passes a row that serves what its key's head serves, compared by
  the hash of the served value, and a row the review handler granted its exact permit;
  it refuses every other with 403 `AUTH_INSUFFICIENT`, `reason: "review_required"`, and
  nothing of the batch is stored. Both commit functions admit a batch before they tell
  what the refused-value check answers, so a write the rule forbids answers this 403
  whether or not a deletion or an erasure also refuses its value (422 `forgotten`).
- **A row stored in a derived shadow** answers to the rules of its target
  (`proposal_review.rule_scope`): a shadow has none of its own. One that says what the target
  serves passes. A row of the target that says what the shadow serves is new content, which
  the target's readers may not have read.
- **The outcome before the commit.** `memory.set` and `memory.bulk_set` read the rule
  once a pass, before they build a row, and store a covered write as a proposal: a
  row with status `proposed` serves nothing, so the check passes it. A key that holds
  an accepted fact is refused (`memory.set`, 409 `KEY_HOLDS_FACT`) or skipped
  (`memory.bulk_set`, the verdict `review_required`), and a covered batch retires,
  supersedes and flags no other row. The pass hands the rule it read to the check
  (`review_policy.known`), which reads it no second time. Extraction and
  `memory.import` write through the bulk write. The check stays behind every route: a
  covered row that would still be served is refused there
  ([what each write answers](../features/memory/writing.md#the-review-rule)).
- **The judging permit.** A correction plan's dry run of each item runs inside
  `review_policy.judging()`: it is judged as the write of the person who will accept
  the plan, whoever submits it. Only a dry run honours the permit, and nothing else
  enters it.
- **Writes that must publish.** A move and an accepted correction run inside
  `review_policy.require_publication()`. Where the rule would create a proposal,
  the check refuses the write. A refused move returns 403 and keeps the old key.
  A correction that could not publish stays open for review.
- **Fail closed.** The commit function reads the rule before its commit section
  (`server/memory/store/review_gate.py`), with sequential consistency and no cache. A
  read that fails, and a row whose namespace the read did not answer, refuse the write
  with 503 `OVERLOADED`, in a namespace with the rule on or off.
- **The cost** is one point read of `loom.namespaces` on its key `(org, namespace)` for
  every shared write, including a person's. A single read covers both rules and memory
  protection. A pass can reuse that read at commit. Operations that check the rules
  before writing also read them once, or once per pair of shared rows in
  `conflicts.bulk_accept`.
- **The restore permit.** `loom instance import` restores rows that were served in the
  instance they came from, and writes them inside `review_policy.restoring()`; nothing
  else enters it.

Only a person who administers the namespace changes the rule, and it turns on only on a
server that requires sign-in, once every live replica runs the migration that adds the
column ([rolling-upgrade rule 191](rolling-upgrades.md#the-rules)). The change is
inserted with `wait_for_async_insert`, leaves an audit row `namespace.review_policy`,
and moves the organisation's grant watermark and, under the Postgres memory authority,
its policy generation.

### Memory protection

A namespace's `memory_protection` (`loom.namespaces.memory_protection`: `''` is off, and
any other stored value, `people` among them, reads as on) keeps a memory a person stands
behind from every caller but a person. The admission of a memory commit
enforces it beside the review rule, under either authority, whoever the row belongs to
and in every scope.

- **What is protected** (`server/memory/domain/protection.py::held_by`): a row, neither
  deleted nor expired, that a person pinned, or whose current text a person's attestation
  binds. `pinned_by` and `verified_via` say `agent` for a pin and an attestation that an
  agent made, with a service account's token or a person's (`provenance.hold_mark`), and
  neither protects the row. Their `''` reads as a person's, a row older than the columns
  included. A service account's check of a decision stores `''` in `verified_via` and is told
  apart by its `process:` verifier.
- **Who may change it.** Only a person's own call (`reviewers.own_call`): their own token
  over the HTTP op transport. The same token over MCP, a service account, a worker and a
  token made from another token are an agent's. A process that wires no such test refuses.
- **What an agent may not do** (`protection.refused_change`): delete the row, retire or
  reject it, change its text, unpin it, end its verification, lower its confidence, end it
  sooner, or change its type, scope or repository, reopen it as undecided, set it aside or
  label it `high`, which takes it out of search. A use, a conflict mark, a lock, a file, any
  other tag, a higher confidence, a later end and a sensitivity below `high` pass. The
  refusal is 423 `LOCKED`, `reason: "memory_protected"`, with `held_by`
  (`pin` or `verification`) and `refused_action`, and nothing of the batch is stored.
- **Under either name.** A key has one current version across a namespace and its derived
  shadow ([labels](labels.md#one-current-version-per-key)), and a shadow's rule is its
  target's. A row is judged against the head it is written over and against the head its key
  has under the other name (`protection.compared`). One that would serve in place of a
  protected memory there is refused whatever it says, its text unchanged too: a labelled
  copy has fewer readers. So is a change that adds a namespace to a protected memory's
  label. A retired row, a tombstone and a proposal take no memory's place and are judged
  against their own head alone. A protected memory older than the version reads serve under
  the other name is not the current one and holds nothing there (`protection.held_apart`).
- **Both names in one commit section.** The commit reads the two heads in the statement that
  reads the rows' own. Under Postgres it locks both. On ClickHouse a row stored in a shadow
  takes the fence of its key in the target beside its own, and a row of the target takes its
  own alone, so any two writes of the key wait for each other. A stored memory that a person
  pins or verifies between a handler's read and its commit is found there. Under Postgres a
  key with no head under the other name has none to lock, so the commit judges that name's
  namespace by its generation too: a memory created there before the commit's write makes
  the write miss, and the row is judged again against it
  ([the write path](storage-authority.md#the-write-path)).
- **What a labelled caller is told.** The refusal of a text whose label names a namespace the
  memory's does not carries no `next` (`RefusedChange.apart`): a request holds the text, and
  the memory's readers read it. A refusal over a memory stored in the shadow carries none
  either: a request finds only a memory of the namespace itself. A refusal over a memory the
  caller may not read has an empty `memory_id`, `version` 0 and `refused_action: "text"`
  whatever the write said (`MemoryProtectedError.withhold`), so the caller's own text is not
  compared with the memory's for them, and an entry of a call over many that reports the
  refusal says no more. It does say that a protected memory holds the key, and in `held_by`
  whether by a pin or by a person's verification.
- **What stands beside it.** Reads would rank an agent's pin above the person's row, so
  an agent's new pin, and a new text or scope under a pin an agent made, answer the same 423
  while a pinned row a person stands behind holds the key and scope under another identity
  (`pin_guard.pin_refusal`). A `memory.bulk_set` answers such an entry in
  `skipped_protected`.
- **An agent's word keeps the person's.** An agent's pin over a person's stays the person's.
  An agent's `memory.verify` over a person's attestation of the same text moves
  `confirmed_at` alone, and its `memory.set` of the same text over a protected row keeps the
  row's type, scope, repositories and higher confidence and, where the write names neither,
  its end and sensitivity, with the rule on or off: the sensitive retention window ends no
  such row sooner. An end that has passed is not kept: the row is served again. A
  `memory.update` that keeps the text keeps the stored sensitivity too; the sensitivity
  sweep labels a secret in it. That `memory.set` and that `memory.update` retire no
  protected row as a duplicate of a near one (`protection.undemoted`). A `memory.bulk_set`
  entry that repeats the text and changes no pin, expiry, sensitivity, scope or stage writes
  no row, whatever repository it names. One that changes any of them is stored as sent,
  except that one with no scope keeps the row's `repo:` tags, and under the rule one that
  weakens the row is left out of the batch.
- **Who a pin belongs to.** A person's own call that asks for the pin makes an agent's pin
  theirs. A pin a write only carries keeps its maker (`provenance.carried_pin`): a rename
  that keeps the text (`memory.move`), `decision.outcome` and a correction in
  `decision.review`. A person's pin ends when the row expires: a `memory.set`, a
  `memory.bulk_set` entry or a new text in `memory.update` with `revive` over the expired
  row pins for its writer.
- **A person's edit vouches.** A person who changes a text a person verified, on their own
  call, verifies the new text (`protection.vouched`). Text an extraction wrote on that call
  (`memory.set_from_messages`) is not theirs: the attestation stays on the text it replaced.
- **Before the first write.** The commit reads both rules in one statement an organisation
  (`review_gate.rules_for`) with sequential consistency and no cache, and a read that
  fails refuses with 503 `OVERLOADED`. `decision.review` and `memory.verify` of a decision
  store a review record first, so they ask before it (`protection_gate.refuse_early`), and
  so do a delete, which journals its removal first, `memory.move` and
  `memory.dedup_resolve`, whose first write would stand after a refusal of the second.
  `memory.set`, `memory.copy_to` and `memory.cross_promote` judge a labelled row before they
  store its label state (`protection_gate.refuse_row`). A delete names in its record no
  version the caller is not served and may not delete, and leaves it.
- **One read a pass.** `memory.set`, `memory.update` and `memory.bulk_set` hand a rule they
  read before their commit to it (`review_policy.known`), so one answer judges the write.
  Under Postgres they take the policy generations before that read, so a rule changed after
  it stops the commit.
- **Skip and count.** An operation or a worker over many memories asks once
  (`protection_gate.skipper`) and leaves each protected row, counted in
  `loom.memory.protected` and, where the operation answers, in `skipped_protected`. The
  commit stays behind it: a row that turns protected in between refuses its batch there.
  The batch is then read and judged again (`protection_gate.rejudged`; every supersession
  goes through `RetirementTracker.retire`, which calls it), and the row is one more row
  left. A batch refused again in each of `LOOM_PG_ADMISSION_ROUNDS` passes past its first
  refusal answers 503 `ADMISSION_CONTENDED`, with the batches before it written.
- **A key held under its other name.** A batch reads the other names once a commit has
  refused it (`protection_gate.rejudged_apart`), and a restore on every pass, so an
  unrefused batch sends no statement more. A key where a row would take the place of a
  protected memory is one more left by `memory.bulk_set`, a rollback and a `memory.touch` of
  many keys. A write that only marks a row leaves it as well: a conflict flag, a verdict, a
  hypothesis's status, a run's retention and the flag on a summary whose source is gone. The
  write that led to the mark stands. A verdict that would retire a row, and a retention,
  leave one a person pinned or verified since it was read too, and a verdict that only
  flags such a row lands. A proposal in the batch is written, since it takes no memory's
  place.
- **Exempt.** `protection.exempt(cause)` is opened by a handler or a worker's tick, never
  by a store function, for one of seven causes: what a stored review record says
  (`review_record`), the label of a secret the sensitivity sweep's detector reads
  (`sensitivity`), an erasure and its replay after a restore, a redaction, a memory's own
  expiry (`retention`), the import of an exported instance (`restore`) and the removal of
  a source (`source_purge`).
- **Every writing op has a class.** `protection.ROUTES` names what the rule does in each op
  that can change a memory (`checked`, `skips_and_counts`, `exempt`) and lists the modules
  that skip or are exempt. `tests/unit/test_memory_protection_routes.py` fails for an op
  or a module it does not name. `tests/integration/test_cross_principal_leakage.py` calls
  every op that can change a live memory as an agent, on a memory a person pinned and on one
  a person verified, or on the one of the two the op acts on, and fails when it changes. The
  file lists every other checked or skipping op with the reason why it changes nothing that
  only a person may change.
- **Turning it on and off** (`namespace.admit_person_rule`, which also judges the review
  rule). Only the person's own call changes it: a token they made for an agent would
  otherwise turn it off and then change what it protects. The `loom` command asks at a
  terminal before it sends the change, and sends nothing without one. `people` waits until
  every live process runs `MEMORY_PROTECTION_MIGRATION`
  ([rolling-upgrade rule 705](rolling-upgrades.md#the-rules)). The write, its audit row
  (`namespace.memory_protection`) and the generations it moves are the review rule's.
- **Sign-in off.** No call can be told from a person's, so the rule judges none, and the
  server logs at start the namespaces whose stored rule rests.
- **The cost** is the review rule's read, also for the commits that rule does not cover: a
  private write, a person's write through an agent, and an agent's or a worker's delete,
  rejection or proposal. Under Postgres those commits hold the policy generation too, so a
  register between their read and their commit answers 503 `ADMISSION_CONTENDED`. A person's
  own call sends no statement for it.

### Private notes

A person's private note about a team is an ordinary memory in the person's own namespace,
so that namespace's grants decide who reads it: the person, the agents that use their token,
the organisation's admins, and any other token made for every namespace (`*`), such as an
auditor's. The team's namespace never holds it (`server/memory/app/private_notes.py`).

- **Open once every server keeps notes private.** A build without the field saves the text
  in the team's namespace, and one that does not cut what a session repeats files it there
  later. So `memory.set` or `memory.pin` with `private: true` answers 503 `OVERLOADED`,
  `reason: "rollout_incomplete"`, until every live server runs migration
  `377_private_notes_gate.sql` (`PRIVATE_NOTES_MIGRATION`), and until then the MCP listing
  leaves the field out. `GET /v1/whoami` says in `private_notes` whether the caller can keep
  a note private, and if not, why and what to do. It makes no namespace: the token of a
  person who has none is judged on the one their first note would create.
- **Addressed before the gate.** `private_notes.address` runs in both transports before
  validation and authorization and rewrites the call: `namespace` becomes the person's own,
  `user_id` and `session_id` become `-`. Authorization, the read scope, policy, quotas,
  webhooks and the write all act there. The handler refuses `private: true` of a call that no
  transport addressed (`why: "not_addressed"`), so a worker or an in-process caller cannot
  save the note in the namespace it names.
- **Whose note.** The person behind the token (`own_namespace.person_behind`). Their own
  namespace is the oldest active one they own whose name has a personal form
  (`private_notes.home_of`); a person who has none gets one. A service account
  (`no_person`), a token that does not reach the namespace (`no_reach`) and a server without
  sign-in (`no_sign_in`) are answered 403 `PRIVATE_UNAVAILABLE`, whose message says not to
  save the text to the team instead.
- **The mark.** The tag `private-to:<team>` marks the note. It is a reserved tag
  (`record_kinds.RESERVED`): the server drops one a caller sends, and keeps it through every
  rewrite and rename. A copy to another namespace has none. It is part of the memory's
  [scope](memory-architecture.md#scoped-memories). A consolidation leaves the note out,
  since a merged row would hold the tags of two teams.
- **What the team can see.** A team reads its namespace's call ledger, audit log and policy
  decisions. The rows of a private save, of its refusal and of a move are filed in the
  person's own namespace, or under `-` while that is not known (`request_work.file_in`). So
  are the decision of a history rule of the team that judges the move and the
  `namespace.restricted_access` row of a restricted team, which names the team in
  `restricted`. A move that lands leaves one audit row in the team, which names the team's
  memory. A conversation the team's namespace records still holds what the person typed,
  which the answer says (`recorded_conversation_note`).
- **What a session leaves the team.** A session that wrote or read a note repeats it in its
  turns, its commands' output and its reports. Before a call stores or queues such a text in
  another namespace, each sentence that restates a private note of the session's person is
  cut (`server/memory/app/private_echo.py`), whatever team the note is about: a session's
  MCP calls and its hooks carry different ids, and nothing else ties them. This covers the
  turns, session values, served keys and facts of `memory.set_from_messages` (a dropped fact
  is counted in `dropped_private`, for the person alone), `observe.record`,
  `session.brief_save`, working memory, and the texts, check names, metadata and reflection
  of a run. An agent's own `memory.set` into the team, a question it asks, and the
  conversation records of a namespace that keeps them are stored as sent.
- **A note saved after the text.** What is stored or queued is cut again before more is made
  of it. A deferred extraction cuts its turns when it runs, for the stored owner of the
  session. The pass that distils a session's observed steps cuts each step by the notes of
  the person who wrote it, whose token may be revoked since, and extracts one person's steps
  apart from another's. `run.complete` cuts every text the run's row holds and the keys it
  recalled. The server's own close of a run or an MCP session that its client left open cuts
  the same texts, by the notes of the person who began it.
- **What counts as repeating.** `server/memory/domain/private_echo.py` compares words, not
  meaning, and leaves the common ones out. A sentence is cut when four fifths of its words
  stand in one passage of a note, a run of neighbouring sentences of about 40 words, or when
  it holds four fifths of the words of one of the note's sentences. A sentence of two words
  counts only when they stand side by side in both. A secret or a name alone on its line, in
  its field or in an item of a list, such as a password or a number, counts together with
  what stands before it: the line, the field's name or the item. A paraphrase is not
  recognised: of the 12 restatements in `tests/fixtures/private_restatements.json`, the four
  that share under half of their note's words all reach the team. Neither is a sentence a
  client cut short before sending it. The newest 20,000 texts of a person's notes are
  compared, earlier versions and deleted notes included; the server logs a warning at that
  number.
- **A note that moved to the team.** Its text is the team's, so a sentence of it is not cut,
  though an earlier version of the note held it too. A sentence that only an earlier version
  held is still cut. One that says it together with the team's text beside it is cut when it
  holds a word of the note that no moved note holds.
- **A note's key.** It is cut as a word of its own and at the end of a longer name, as in
  `[memory:<home>/<key>]`, unless the team holds a memory under that key. A key is looked for
  when it is unlikely as plain text: with a `/` or a `:`, with a digit and six characters or
  more, or of three joined parts. `release-notes` or a date is not. An entry of an object
  whose name is such a key goes with its value.
- **When the notes cannot be read.** The call answers 503 `OVERLOADED`,
  `reason: "private_notes_unread"`, within a second a read, and stores no memory; a deferred
  extraction stays queued. `run.begin`, `run.progress` and `run.intent` keep their row with
  these texts empty, so that no run is lost, and a begin sent again leaves the texts its run
  already holds. `run.complete` stores nothing, and the server's own close waits for its next
  pass.
- **What the reads show.** A read of the team by the note's owner carries their notes about
  it apart from the team's rows: up to three in `memory.search` and `loom_search`
  (`private_results`), up to 50 on the first page of `memory.list` (`private_entries`,
  `private_total`), up to two after the rows of `memory.for_file`, in `memory.get` one
  under a key the team holds no row of, and up to three in `context.pack`, five at a session
  start (its [`private_notes`](../features/unified-search.md#contextpack) section, whose first
  line names the person). `private_notes.reach` decides who the owner is and
  answers nobody for a service account, a token bounded to one user or session, one that
  does not reach the person's own namespace, and a reply narrowed to an audience. For
  everybody else the answer is, byte for byte, the one without notes. A note about another
  team is not beside this one's rows: it is labelled where a read of the person's own
  namespace meets it, and left out of the reads of taken-up namespaces.
- **What an empty answer says.** The sentence that names where a read looked (`searched`)
  is built from the caller, the request and how far the read got: the namespaces it read,
  those it ended before on a close match, which a later check can still withhold, and those
  whose read failed. It never says that a row the caller may not read matched. Whether it
  names the private notes depends only on the caller and the request
  (`private_notes.searched`): it names them to a person who has written none. The team's
  ledger row counts another sentence, that of a search that read the notes and every
  namespace of its scope but those whose read failed, and found nothing. So the row does
  not tell that a note answered the search or ended it early, nor that the read of the notes
  failed. The row of a `memory.get` whose read of the notes failed is filed in no namespace.
- **What such a read records.** Receipts and served counters go to the person's own
  namespace, and a run that was served a note has [read](../features/runs.md#run-reads-and-parent-runs)
  that namespace. The team's ledger row counts the team's part of the answer
  (`private_notes.team_part`): its keys, tokens, hits, candidate count and reply cut leave
  out the notes, those an `all_mine` search ranked among its results or past them included,
  and those `memory.for_file` read because the request names the person's own namespace. So
  do the search's trace, query-node and exposure rows (`private_notes.team_rows`). A
  `memory.for_file` reply cut in its text, which holds the notes' lines, is recorded as cut
  even where the team's lines alone would fit. A `memory.get` that a note answered is filed
  in the person's own namespace. The row's latency and statement counts are those of the whole
  call. The latency budget of a `memory.list`, and of a `memory.get` whose key the team holds
  no row of, is the same for every person whose notes it asks for, whether they have one or
  not.
- **What a run records.** A run is the team's: its row, metadata, reflection and usage
  events name the team's memories alone. `run.complete` and `run.begin` ask whose each key
  they are sent is (`private_notes.split_keys`). A key that both the team and the person's
  home hold is the team's, a deleted memory's key included. A note the person reported as
  used, misleading or likely used is labelled in their home under the run's id, and a key
  neither holds is dropped, as is every key the team does not hold while the home cannot be
  read. The person alone reads what they reported, as `private_used` on `run.complete` and
  as `private_signals` on `run.get` and `run.list`: these read the caller's own home, which
  holds no other person's report, and the caller's run has then read that namespace.
  `run.retract_credit` on the run takes those labels back too and counts their notes in
  `private_retracted`, for the person alone. The audit row of a `run.begin` or a
  `run.complete` is made from the split input. For a caller whose private notes are not
  read, nothing is split and nothing is read.
- **A slow or failed read.** The notes are read beside the team's rows and cut (300 ms, 500 ms
  for `memory.for_file`), and not read when the ClickHouse pool has no free slot: the answer is
  the team's and `degraded` says `private_notes_unread`. That a person has no note about a team
  is kept for 30 s in each server process, so a first note saved through another process can
  take that long to show.
- **A reply over its budget.** `memory.search`, `memory.list` and `loom_search` fit the team's
  answer first and add the notes there is room for (`ReplyShape.spare`), so the notes never cost
  the caller a row of the team. `degraded` says `private_notes_unread` when some are left out
  and the note itself fits.
- **The move.** `memory.move_to_team` needs the writer role in both namespaces. The team's
  row, with the note's author, dates and expiry, and the note's tombstone go in one insert
  over the rows they were built from, so a failure leaves both namespaces as they were. The
  team's row applies everywhere: a note kept for one session, branch or person loses that
  limit, as [`memory.apply_everywhere`](memory-architecture.md#scoped-memories) lifts it, and
  its `lineage:` tag, which names a session of the person's. Its `repo:` tags stay. A
  memory of the team's that already holds the text stands for the note, which is then
  retired alone, in an insert that checks that memory too. The team's blacklist, review
  rule, pins and conflict check judge the text as they judge a `memory.set`, by the note's
  own date, and under `newest_wins` a row that search returns retires the team's memories of
  its key from other sessions. A key the team holds with another text, with the same text for
  another repository or in [another scope](memory-architecture.md#scoped-memories) (a session,
  a branch, a person), or in a row no read serves (a proposal, a redirect, an ended memory)
  answers 409 `KEY_TAKEN` with both texts, the team's withheld when it is of high sensitivity. A
  superseded or rejected row holds no key, but a lock on the one the move would write over,
  `no_delete` too, refuses it (423 `LOCKED`). The key a note had before a rename, a missing or
  ended note and a caller whose private notes are not read (a service account, a read
  narrowed to an audience) answer the same 404.

### Who decides a proposal

`memory.proposal_decide` takes a writer. `proposals.decider_for` reads the caller once per
call, and `proposals._gate` refuses with 403, before any read, a caller who may decide no
row:

- **(a) An administrator.** A person with admin on the namespace accepts a proposal it is
  independent of (`reviewers.reviewer_subjects`) and is recorded in `verified_by`; an
  administrator rejects and reopens any proposal. Where the namespace's `review_policy`
  is `off`, the person also accepts a proposal they made on their own call
  (`reviewers.reviews_own`): a token of their own, made from no other token and no
  third-party client's sign-in, over the HTTP op transport, never MCP. That acceptance
  attests nothing: `verified_by` stays empty and its audit row says
  `self_accepted: true`. The rule is read only for such a call; a read that fails
  refuses the call with 503. A skill publish follows the same rule
  ([skill packages](skills.md#a-decision)).
- **(b) The one user** of a server without sign-in, over the HTTP op transport from a
  loopback peer, decides as an administrator with independence waived
  ([the one user](#the-one-user)).
- **(c) The writer, in its own namespace.** Where the namespace is the caller's own
  ([own](#session-reach)), a writer, a service account included, keeps, drops and reopens
  the session memories it wrote (`source_class` `extracted` with a `session_id`), and
  nothing else: any other row answers `not_writer`. Its keep attests nothing:
  `verified_by` stays empty, so a read that keeps only verified memories leaves the row
  out, and its audit row says `self_review: true`. Elsewhere a writer that is no
  administrator decides nothing.

The own read is `capture_review.own` over `namespace_is_own`. A read that fails is not
own, and only a True is cached (`memory.own_namespace`, for `grant_cache_ttl_seconds`), so
a failure never grants and a lost claim applies within the cache's life, as a revoked
grant does. The entry is the credential's (its id and subject): a default
`loom mint-token` token and a personal token share a subject, and only the second acts as
the person. A server pass that chose its rows itself, the owner's policy, decides as
`proposals.INTERNAL`, which rejects and never accepts.

### Person or agent for documents

A person protects a knowledge document, or every document under a namespace's address
prefix, so that agents cannot change it
([protected documents](../features/living-documents.md#protected-documents)). The
review asks one question of each write: who is acting. It is the actor a document act
is judged as (`document_rules.review_actor`, which is `provenance.acting_actor`): a
`human:` actor is a person, every other one (a service account, a pipeline, a command)
an agent. A token's kind decides: signing in, `loom login` and `--user-token` tokens are
people; Standard and My coding agent tokens are agents, and so is a bot's delegation
token, which writes as `process:<person>` ([bots that read as a person](delegation.md)).
On a server without sign-in that only this machine reaches, the one user is a person on
their own HTTP call from this machine and their agent on any other call
([the one user](#the-one-user)), so protection there holds against MCP calls only.

Setting or removing protection and prefixes is a person's act (`require_person`): an
agent's token, and any call not served over HTTP whatever its token, is refused with 403
`person_only` (`invocation.call_transport`), since an agent reaches MCP with a person's
token as easily as with its own. Both fields are hidden from MCP tools. Removing a
document's protection takes the person who set it, under any alias of their subject, or
an administrator of the namespace. Turning protection on is refused where it would not
hold: on a server that requires no sign-in, where any caller writes as the person
(422 `signed_out`), and until every live replica runs the migration that enforces it
(503 `rollout_incomplete`), since an older build writes past it.

An agent's refusal names the person who protected the document only where the caller
reads the document's namespace. A setting that would close marks on documents of a
namespace the caller cannot read (`judge_scope_change`) answers 403 `person_only` with
one text for every cause, naming no namespace, prefix, person or date. A refusal text
never names a tool a person uses to get past it; it tells the agent to tell the user.
Every protection change and prefix change is an audit row (`knowledge.protection`,
`knowledge.protected_prefixes`) with the actor and the client channel. A collection's
rules (`collection.document_rules_set`) are the same person's act, for an administrator
of the collection, and add one `collection.document_rules` row naming each field it
changed; the rules a new child collection copies are audited as set ones, with
`copied_from`.

What this does not stop: an agent that runs commands in a shell holding a person's
`loom login` session acts as that person. `loom call` sends a person's act, or a
confirm of a protected document, and `loom namespace set` a change of the protected
prefixes, Agent drafts, the classification or [memory protection](#memory-protection),
only after asking at a terminal, and both exit 2 with no terminal
([the full list](../reference/cli.md#calling-an-operation)); a program that drives a
terminal or calls the HTTP API with the stored session gets past it. `namespace.get`
tells a caller whose token writes as a person where protection does not hold its writes
(`document_rules_note`). Give agents their own tokens.

### History policy

`LOOM_POLICY_MODE` (`off` by default, `shadow`, `enforce`) turns on rules written with
`policy.set` over the event ledger (`server/identity/app/history_policy.py`, `policy_gate.py`). A
rule can `forbid` or `require` an op given what the same agent, session or user did
before. The gate runs after authorization and before the handler, for the namespace the
role gate checked the caller's role on, and for no other. Every ask the transports' gate
and a handler's `gate_row` make for one call binds the `formerly`, `count_within` and
`not_since` leaves, and files the decision row, under the agent, user and session the
call's ledger row is filed under (`ledger_identity` in `server/transport/_common.py`):
the ones the call sent, an empty one as it is, whether or not the op's input declares the
field, `-` for one it did not send, and the user a token is pinned to. The session of a
call that names none, or sends an empty one, is the conversation its client declared
(`with_declared_session`); an empty session is kept as it is only when the client declared
no conversation. A history rule keyed on session counts by the declared session, which the
client chooses; a limit that must hold against the client is keyed on agent or user. Over
MCP a call that names no agent, or names its connection's, is filed under the connection's
agent, whatever the op (`request_work.connection_agent`, noted where the transport binds
the caller). For a call addressed
by a row's id, and for a copy into another namespace, the handler admits the caller on
the namespace that holds the row, or on the one the copy writes to, and then asks the
gate for that namespace (`policy_gate.gate_row`), before it writes or serves. The handler
asks for no namespace it does not admit the caller on: a call by id is then answered as
for a missing row, and a copy is refused 403 `AUTH_INSUFFICIENT`. The handler of
`blacklist.sweep` asks for the namespace of a namespace pattern once it has admitted the
caller as a writer there, beside the gate's ask for the namespace the call names; for an
org or a global pattern it admits the caller on no namespace and asks for none. The
handler of `erasure.status` checks the caller on the namespace of the erasure of a
namespace or of a session, with a token and on a server that verifies none, and asks for
that namespace; an org admin's read of the status of a collection's erasure is admitted on
the org and asks for none. An op whose namespace
only its handler checks is judged the same way, once the handler has admitted the caller.
The handlers of `code.why`, `code.catch_up` and `code.draft_targets` ask for the code
namespace they read, which for a call that names a repository and no branch namespace of
it is its trunk, and an unreadable repository is answered as an unknown one. The handlers
of `audit.list` and of `memory.verify` by key ask for the namespace the call names, as do
the handler of `extraction_policy.get` for an admin of the namespace whose rules it reads
and the handler of `namespace.register` for an update of a namespace that is registered,
and the handler of `code.draft_doc` asks for the namespace it writes to: the one the call
names, else the repository's trunk. The handler of `assistant.feedback.submit` asks for the
answer's home namespace once it has admitted the caller to label the run and checked them
there as a viewer; a run's asker or audience member that check refuses labels it, and the
call is filed under no namespace, while one that check cannot verify is refused 503. For a
person's `wrong` it also asks for the namespace of each item it files a review draft in,
the home namespace included, judged as a write, once the labeler passed the viewer check
there and before any item there is read; no draft is filed there when a rule denies it or
the rules cannot be evaluated, and the stored label stands. The handler of
`assistant.feedback.close` asks for the answer's home namespace once it has admitted the
caller there as an admin. A call to such an op whose handler admits the caller on no
single namespace is judged by no namespace's rules
([history policies](../features/tasks-and-decisions.md#history-policies) lists them). The
handler of `knowledge.get` with `items` asks for each other namespace an item is read in,
once it has admitted the caller there as a viewer and before it reads any item
(`policy_gate.gate_namespace`). The handler of `knowledge.get` of an entity address asks for
the namespace that holds the record it serves, when that is another than the call's, once
the record is found: for a read of one address before the record is served, and for an
entity item before it reads any item of the call. In `enforce`:

- a denial is 403 `POLICY_FORBIDDEN`;
- an evaluation error denies a write-shaped op (`writer` or above) and a review draft, and
  allows a read.

A `breadth_within` rule, over `loom.memory_exposures`, caps how much of a namespace one
credential is shown per window. A call files its exposure rows under the agent of its
validated input, whatever read its handler makes, and under the user and session of that
read. Where the call names no agent, that agent is the op's own default or the one the
transport fills in ([history policies](../features/tasks-and-decisions.md#history-policies)
lists them). A leaf keyed by agent, user or session is therefore bound, before the handler,
to the three of the judged call's validated input and to the user a token is pinned to, and
in a handler's ask to the ones the call's ledger row is filed under, but for a declared
conversation: no exposure row carries it, so the session is then `-`. For user and session
it is bound to the label without the white space around it, `-` when nothing is left, which
is the label the exposure rows carry; an empty agent is bound to `-` too. A marked call
files no exposure row, so the leaf's statement also reads whether the trace holds a marked
call in the window under either label, the one the call's exposure rows carry or the ledger
row's, and in a handler's ask under the ledger row's and the label the leaf counts under:
that label, without the white space around it for a leaf keyed by user or session, and `-`
where it is empty or nothing is left; where it does the leaf is unknown, and an enforcing
rule refuses the call, a read included ([the mirror](document-sources.md#the-mirror)). See
[tokens and grants](../guides/tokens-and-grants.md).

## Identity modes

The modes (`single-user`, `trust-network`, `gateway`) are described in [identities and
namespaces](../concepts/identities-and-namespaces.md) and their settings in
[deployment](../operations/deployment.md). Never expose `single-user` beyond the local
machine: auth is off. Its one caller is also why a single-user HTTP call with no token may
leave out `org`, and on an everyday memory or search op (`SINGLE_USER_FILLED_OPS` in
`server/transport/gates.py`) `namespace` and `agent` too: they are filled with the
install's own before validation and authorization (`with_single_user_identity`), as MCP
fills them (`_caller_defaults`). Every other op names its namespace and agent, since for
many of them the namespace or agent is what they act on: an admin or namespace op that
leaves its namespace out is refused, never run on the install's. The one listed delete,
`memory.delete`, acts on the key it names, in the install's namespace, under any agent of
the same user, as it does for a named agent. A call with a token is filled with nothing,
nor is any call in another mode, so tenant isolation and failing closed are unchanged
wherever a token decides who the caller is. Caller identity and token-management routes
use the deliberate dev identity only when no credential is supplied. A malformed bearer
or another authorization scheme is refused; auth off does not turn it into `you`.
The dashboard with auth off is that single user too: the page names its subject and org
(`window.__LOOM_AUTH_OFF_SUBJECT`, `window.__LOOM_AUTH_OFF_ORG`), forgets a token a past
sign-in left in the browser before its first call, so no call acts as that token's owner
(its session on the server is not revoked, as a pasted `loom login` token may still serve a CLI),
and lists the namespaces the user's grants name (`namespace.list_mine`,
`/v1/me/sharing-summary`), not every namespace of the org.
MCP's `open` mode retains its separate [authentication rules](../reference/mcp.md#authentication).
In `trust-network`, passwords are argon2id and there is no email verification or password
reset. In `gateway`, Loom never sees a
password.

**Agent claims.** An agent account is unclaimed while its password is its claim code
(`UNCLAIMED_SQL` in `server/auth/claim_codes.py`): a hash under a `claim:` prefix, which agent
sign-up writes, or, for an account made before the prefix, a plain hash on an agent sign-up's
shape (an `agent-` name that is its own owner, with no email) without the claim's tag. Only
sign-up writes that shape, no settings write changes the owner, the email or the password, and
every other account with a password names an email but a claimed agent's, which carries the
claim's tag. Linking an account to an SSO email (`loom
sso link`, the one operator step that writes an email on a password account) refuses an
unclaimed one (`is_unclaimed`, the same rule on a row already read); the claim page is closed
under SSO, so such an account is claimed with SSO off, or released with `loom claim-release`.
No password sign-in (`/v1/auth/login`, the OAuth authorize form, the device grant) accepts an
unclaimed account.

The claim page (`server/identity/app/agent_claim.py`) checks the code under the password
sign-in limits and hashes the new password only once the code is proven. Holding the account
from read to write, it cuts off every token the namespace's subject was issued before
(`account_admin.end_tokens`, which also ends each OAuth and device session at its next
refresh), replaces the code with the claimer's own password, adds the tag
`machine:agent-signup:claimed`. Once it releases the account it reads the row back with
sequential consistency (for at most 5 s), waits `CLOCK_SKEW_S` (5 s), and cuts off once more,
for a sign-in with a plain-hash code on an older replica while the write was landing, then
audits `auth.agent_claimed`. No lease bound can stop these steps, and they run in a task of
their own, so a client that disconnects does not stop them either; a shutdown waits for them
alongside its other drains, for up to 20 s. An insert that reports any failure is read back
(for at most 5 s): when the row holds the new password the claim goes on as written; otherwise
it may still land, so the cutoff after it still runs and is waited out, the claim is audited
with `confirmed: false`, and the page lists the other grant holders and asks the person to try
their password before submitting again. The account's lease is released either way, so an
insert that lands after that read can still replace a claim that another submit with the same
code made meanwhile; both proved the code. A second submit of the same form that proved the
code too finds the account claimed once it holds it and waits to a bound past the first claim's
last cutoff, counted from that moment: 5 s for the first claim's release to return (assumed,
not enforced) and 5 s more for a check that its write landed, the read-back's 5 s, the skew
wait, the cutoff's own margin (`CLOCK_SKEW_S` + 1) and `CLOCK_SKEW_S` for the first claim's
replica clock running ahead, 31 s, then the usual wait for every replica's clock to pass it.
Only then does it tell the person to sign in. A submit that finds the account busy past the
lease's wait answers 503 with `Retry-After`, saying an earlier submit may still be claiming it.
A failed read-back is logged and the wait and the cutoff still run; a failed second cutoff is
logged, the claim stands, and the page waits past any cutoff the failed call could have stored.
`namespace.register` carries a `machine:` tag forward from the row and drops one from a form,
on this build and the one before it, and a trust's name never holds `:`. On this build the
claim's tag does not bind the namespace's owner as a trust's tag does; the build before binds
it, which keeps a claimed namespace's owner as the claim left it. The page answers once every
replica's clock is past the later cutoff, so the claimer's next sign-in is not ended by it. A
second claim finds no code and is refused, so whoever kept a copy of the code cannot sign in as
the namespace afterwards, nor keep a session it started with the code. The claim ends no grant
and no setting: what a session with the code gave another subject, or set on the namespace,
stays. So the `auth.agent_claimed` audit row records every subject with an active grant on the
namespace other than its own and the agent's token while that holds the `writer` role sign-up
gave it (`other_grants`), and the page lists them again once every replica has refreshed its
revocations past the claim's cutoffs (`LOOM_JWT_REVOCATION_CACHE_TTL_SECONDS` later) and asks
the claimer to review the grants and every namespace setting. A replica whose revocation
refreshes keep failing serves its last snapshot for up to
`LOOM_JWT_REVOCATION_MAX_STALE_SECONDS`, so there a code session can act, and a grant it makes
be missing from the list, for that long. The new password may not be the code. An agent account
whose password is a plain hash of its code and that has no claim tag is unclaimed, even when a
person has signed in with that code: whoever holds the code and claims first wins, so its owner
claims it at once. An agent account with a plain-hash code and an email (one linked to an SSO
email) is not unclaimed, and the claim page refuses it, while its password is still the code;
under SSO no password sign-in is served, and an operator who turns SSO off first releases such
an account with `loom claim-release`.

During a rolling upgrade a replica of the build before still signs in with a plain-hash code,
and its sign-in reads `loom.namespaces` without sequential consistency. After the wait, the
later cutoff ends every token any replica issues up to `CLOCK_SKEW_S` + 1 seconds (6 s) after
the write read back, for a replica whose clock leads by up to `CLOCK_SKEW_S`. On a single
server the write is visible to every read at once. On ClickHouse Cloud a read without
sequential consistency on a replica that trails the write by more than that margin can still
find the code and issue a token the claim does not end; that window closes when no replica of
the build before remains. A self-hosted replicated cluster sends every Loom process to one
replica, as the read-your-writes section of [ClickHouse](clickhouse.md#read-your-writes) asks.
A replica of the build before refuses a prefixed code at once, without the full hash it spends
on an unknown name, so its answer time tells an unclaimed agent account from no account, during
the upgrade and, after a rollback, while such an account stays unclaimed.

Restoring `loom.namespaces` from a backup taken before a claim brings the unclaimed account
back: the claimer's password is gone and the code claims the namespace again, for whoever holds
it. Claim it again at once after such a restore.

**Impersonation.** A subject in `LOOM_TRUSTED_CALLERS` may send `X-Loom-On-Behalf-Of` over
HTTP to act as another principal. The header's subject becomes the effective subject, and
`impersonated_by` records the caller on its `agent_events` rows. A subject revoked outright
or deprovisioned, in any case and under any spelling it holds in the org the request acts
in (itself, and the handle and email of each active account of it whose email is
verified, less an address that spells another subject), is not acted for (403), nor is a
bot that is revoked outright or disabled, nor any of its agents (a disable leaves their
grants). Of the `sa:` subjects, only an active bot
and its agents are acted for: any other is a token's own subject, whose direct grants belong
to the token and must end with it, and a token ends in ways its directory row does not record
(an expiry, a revoke by `jti`, a cutoff on its maker or on itself). A trusted caller acting
for one would keep reaching what a dead token held. An actual personal bearer still needs
its current row, creator and every lineage subject to pass the complete provisioning check
in an enforced cell with SCIM on. A token minted under a subject without `sa:` cannot be
told from a person's, and is acted for until its subject is revoked outright. A request that names no org, from a caller whose token is for every org, has no
org to read spellings in, so only the subject as sent is checked. An unverified email is not
held: revoking a stranger's account that typed someone's email does not refuse acting for
that email. Sign-up refuses a trusted caller's own subject as a name (the sign-up rule under
roles above). Sign-up refuses a handle the caller acts for as a new name only once a row
reserves it there (the sign-up rule above): a service-account caller, or one acting in
another org, provisions nothing there, so acting for `carol` alone does not stop a stranger
signing up as `carol` and sharing that subject. With self-signup open, have a trusted caller
act for email subjects, which a sign-up name cannot spell, or grant each handle in
`LOOM_SELF_SIGNUP_ORG` first ([tokens and grants](../guides/tokens-and-grants.md)).

`/v1/whoami` sent with `X-Loom-On-Behalf-Of` reports how a call resolves the header:
`effective_subject` is the subject the call runs as and `impersonated_by` the trusted caller
acting for it, `""` when the header is ignored, as it is from a bearer outside
`LOOM_TRUSTED_CALLERS`. An end-user token reports the service that signed it as
`impersonated_by`, with or without the header. `act` and `acting_for_mode` say who acts and
how, from the same resolution the op endpoint makes: `""` and `own` for a caller reading as
itself, the bot and `delegated` for a delegation token, the trusted caller and `strict` or
`attribution` for a call that acts for a subject. `wielded_roles` and `reads_org` describe
that call too, from the bearer's own roles ([who wields
platform_admin](#who-wields-platform_admin)), and no `/v1/admin` route serves it. Whoami
answers for the bearer and its own header only: it refuses no subject the header names for
its state, so a revoked or unknown subject is reported as sent, and it lists none of that
subject's roles, groups or grants. To a trusted caller it adds `acted_for_active`, whether a
call for that subject passes the acted-for check above. A header no trusted caller may send,
such as a grant principal, is refused 403 as on a call. `loom whoami` sends `--on-behalf-of`
and `--audience` as `X-Loom-On-Behalf-Of` and `X-Loom-Audience` and prints the endpoint's
answer unchanged after the credential and server it asked, so the two always agree.

**OIDC and OAuth.** OIDC login trusts only the configured issuer's discovery, verified
emails, nonce-bound id_tokens (a refresh's ID token, from Loom's own token request, is
checked without one) and the UserInfo reply for the ID token's `sub`, sends PKCE to the
provider, and refuses a callback whose `iss` names another issuer (RFC 9207). An ID
token that lacks `email_verified`, or `groups` while a platform-admin group is set, is
completed from the issuer's UserInfo endpoint with the access token issued beside it
(`oidc.with_userinfo`): the reply counts only for the ID token's `sub` (OpenID Connect
Core 5.3.2). Where the ID token has no `email_verified`, UserInfo's `email` and
`email_verified` replace its address together, so that verification applies only to the
address UserInfo names; `groups` is filled only where the token has none. An ID token's
own `email_verified` or `groups` is never overridden. With
`LOOM_OAUTH_LOGIN_PROVIDER=oidc` the provider is the only way in: password sign-in and
self-signup are refused, since a local password would bypass the provider's MFA and
outlive a deactivation there.

A verified email reaches a password account only once the account is linked to it
(`loom.sso_links`, `server/auth/sso_links.py`). Self-signup never verified the email it was
given, so linking on an email match alone would hand the account to whoever registered the
address first. The owner links it by proving the account's password once from the SSO
sign-in, under the password sign-in limits; an operator can vouch for a whole domain with
`loom sso adopt`, which lists each account and its owner before `--apply`, skips an email
whose accounts span orgs or owners or that SSO already reaches, and revokes the tokens the
adopted subjects held (whoever registered an address may hold some). It applies only once
SSO is on, when the password no longer signs in to mint a token past that revocation. A linked account keeps
its subject, grants and data. An email whose linked accounts disagree (two owners, two orgs)
signs in to none, and JIT adds nothing beside them. A person who says a password account
naming their address is not theirs goes on to a JIT account, unless an account naming the
address is revoked: offboarding stands, and a squatter's account is released
(`loom claim-release` clears its email and its links) rather than revoked.

Grants follow the same rule: an account's email is another spelling of its owner, and a
grant written under it admits the account, only when the account is an SSO account or a
linked one (`VERIFIED_EMAIL_SQL` in `server/core/grant_sql.py`, read by
`server/auth/aliases.py`, the grant map and `grants.list`). A stored address that spells
another subject (a grant principal's spelling, an end user's revocation key
`<org>/user:<id>`, a service account's subject, which starts with `sa:`, or one with a
NUL; `server.core.principals.account_address_refusal`) names another principal: the alias
reads tie nothing to it or by it and the acted-for check does not hold it, so revoking that
name leaves the owner in standing and revoking the owner writes no such key. The grant map
still counts a grant written under it for the account until the account is linked or
released. `sso.link` refuses such an address and a sign-in counts a provider's as not
verified. A link of an account that stores one leaves the grants and requests under the
address in place, as that principal's, and carries each to the account's subject revoked
([SSO](../operations/sso.md#accounts)). An unverified pair still caps
the account's claims and is still reached by a subject revocation
(`/v1/admin/revoke_subject`), where reaching further fails closed. So revoking the subject
of an account that registered someone else's address also revokes that address; release
such an account instead.

The mirrored-reader identity resolver reads verified contact rows without an alias
cache. A canonical owner remains identifiable without a verified email; neither a raw
email-shaped subject nor a connected-account address proves an email permission. Direct
OIDC sign-in records the signed `iss` and valid `hd` in `sso_links`, after the SCIM check,
under the account's ownership lock and a fresh passwordless-account check. Domain
permissions require that same active contact and linked row, a passwordless account and
the configured issuer. Email suffixes and the JIT domain allowlist prove no domain
membership. A missing domain claim, link change, account release or issuer change denies
the domain. These identity inputs do not expose mirrored documents; mirrored source
creation remains unavailable until the read and session protections are complete.

**Email aliases.** An org admin may enter an extra address of a person as an alias
(`person.alias_add`, `server/auth/alias_rows.py`), and an alias admits nothing until the
person proves it. Loom tokens carry no email, so only the identity provider can vouch for
the address: the person's own sign-in session asks for a ticket (`person.alias_confirm`,
over HTTP only, hidden from MCP, sealed for 120 seconds), the dashboard posts it to
`POST /oauth/alias-confirm` as a same-site form (a `GET` is 405, and the cross-site post
gate refuses another site's post), and that route starts a round trip of its own kind,
`alias_confirm`, with `prompt=login`, so the provider asks for credentials rather than
answering for the session the browser holds; on an org host without a connection of its
own the platform hand-off asks the same way (`server/auth/alias_proof.py`). The callback
hands the round trip to the proof before any account step: nothing is linked, provisioned
or attested and no token is minted. The alias is verified only when the provider's
verified email is its address and the claim check passes again. A verified alias names the
person as a verified email does (`aliases.verified_tie`, `reader_identity.resolve_reader`),
so an access list naming it admits the person, and a grant made to it is written under the
person's login name, even one that is itself an email (`aliases.canonical_subject`). The
gate's grant map holds it too, so a grant stored under the address before the proof admits
the person at the namespace gate (an alias at the gate, below). The spellings an erasure or
a sign-in reads (`aliases.spellings`, `aliases.verified_owner`) stay the accounts' own. The
claim check runs under the org's one alias lease and refuses an address
that two persons claim, that another person holds as an alias not removed, or that is
another account's login name, in any state, or verified email (`alias_taken`); it fails
closed on a read it cannot make. An alias ties its person only while the person's account
is active with a verified email and no other account holds the address
(`alias_rows.admitted`), and JIT provisioning makes no account at an address a person
holds as a verified alias, so an account that comes to hold the address after the proof,
at a mailbox the identity provider reassigned, is never read as the person. Writes and
proofs wait for every live process to run the build that reads aliases
(`rollout_incomplete`), so an older replica never takes an `alias_confirm` callback for a
sign-in.

**An alias at the gate.** The proof page tells the person that Loom now reads the address
as theirs wherever a list or a grant names it, so the namespace gate admits them by a grant
stored under the address, one made before the proof included. The gate's grant read for a
subject (`server/core/grant_cache.py`) holds the verified aliases of the person of each
active account of the subject whose email is verified, beside that account's handle and
email, and folds the rows stored under them into the namespace ranks as it folds the
account's own: a live one admits, any row caps a claim, an acted-for check reaches the
address, and the gate's uncached read of one namespace (`authz.grant_role_for`) takes the
same spellings, so neither read admits by a row the other refuses. A ClickHouse-only
deployment's per-request read of the namespaces a caller's grants add
(`context.resolve_my_namespaces`) takes its spellings from the same map, so the caller's
namespace list names what the gate admits, and `grants.list`, its member count and
`grants.resolve` let such a row set the person's role exactly where the gate reads it
(`server/identity/store/grants.py`, `stranded`).

- Only an alias that `alias_rows.admitted` would admit counts: `verified`, never `pending`
  or `removed`; of a person whose account is active with a verified email; at an address no
  other account holds as its login name, in any state, or as its verified email. The
  statement applies that rule itself, so an alias the claim check or a later account change
  ended admits by nothing.
- The aliases are read in the statement that reads the person's accounts and grants, from
  the store the accounts come from (`loom.person_aliases` beside `loom.namespaces` in
  ClickHouse, the aliases' head beside the registry's under the Postgres memory authority),
  so no decision joins rows of two stores. The read is one statement per (org, subject),
  kept with the grant map, so a request reads no alias: the alias rows are read on their
  primary key, at most 50 per person (the alias setting's upper bound) and 8 persons, and
  the org's registry rows, in one pass for the accounts that hold one of the addresses,
  only when the person has one. That pass reads every row of the org, as the claim check's
  holder read does: the Kelvin fold below has no index.
- An address with a letter beyond ASCII ties nobody at the gate. Neither store folds such
  text as the claim check's `str.lower()` does, so the read could not show that no other
  account holds the address. An ASCII address is held by a name or email equal to it in
  any case, the Kelvin sign (U+212A) read as the `k` it lowers to: it is the one character
  beyond ASCII that `str.lower()` lowers into ASCII.
- Every alias write moves the org's grants watermark (`alias_rows.write`: a claim, a
  proof, a removal; `alias_rows.remove_unchanged`: a directory retirement's removal; each
  in the write's own transaction under Postgres), and so does a user erasure's deletion of
  a person's aliases. A deactivation or registration of an account
  and a link or unlink of an email, which can end an alias's admission, move it too. So
  no cached grant map outlives one of these changes past `acl_watermark_poll_seconds`, as
  none outlives a revoked grant. A registry row whose write moves no grants watermark (a
  first write's registration, `loom namespaces-adopt`, a new collection's directory row,
  which `collections._write_new` writes after the admin grant) still ends the alias's
  admission when its owner is the address, as another account's login name does: a
  cached map outlives that row by up to `grant_cache_ttl_seconds`, the bound of a change
  whose watermark row was never written.
- A grant read that fails, the aliases' part included, refuses as any failed grant read
  does: a cached map stands in only while it is younger than
  `jwt_revocation_max_stale_seconds` and no watermark move has superseded it, and the
  uncached read answers no grant. A missing alias row admits less, never more.

**What the grant reads tell.** `grants.resolve`, which needs the admin role on the
namespace, answers for up to 500 spellings a call which listed member each email or
verified alias folds onto, so a namespace admin learns that an address is a member's
verified email or verified alias, and a `null` for a member's own verified email tells them
that a second active account in the org verifies it or that the member's account is
deactivated. Each answer writes an audit row with the number of spellings asked and an
HMAC-SHA-256 of each distinct spelling, lower-cased, bound to the org and the namespace and
keyed by the root secret (`server.observability.audit.keyed`, which the SCIM audit rows use
too), never a spelling and nothing of the answer
(`server.identity.app.grants.resolve_spelling_hmac`). A viewer reads the row, and no count
of spellings answered tells them whether one is a member's. Without the secret a reader
of the row confirms a guessed address only by making the server hash it under the same
scope, which takes a `grants.resolve` call there and so the admin role on the namespace.
Such an admin, calling it with guesses and matching the values in their own row against
the namespace's other rows, tells which of the addresses they guess were asked about
there, by whom and when; each call that tests guesses writes a row of its own, which
names that admin as its actor and counts the guesses in `asked`. An admin of another
namespace gets other values from their own calls, so the same address asked on two
namespaces gives two values. A rotated root secret parts rows written before it from rows
written after. The ledger row such a call writes (`loom.agent_events`), which
`erasure.export` returns with its `args` to an admin of the namespace and to an org admin,
keeps nothing of the spellings: `subjects` is marked `LEDGER_HIDDEN`, so the row's `args`
and their unkeyed digest (`args._sha256`) leave it out ([Secrets](#secrets)). A row an
earlier build wrote keeps its digest, which a guessed address can be tested against
offline, until ledger retention removes it ([rolling upgrades](rolling-upgrades.md),
rule 712). `grants.list`, open to a viewer, shows a member's alias address in `also` when
a grant row is stored under it.

With `LOOM_SCIM_TOKEN` set, the provider deactivates people over SCIM 2.0 (`/scim/v2`,
`server/auth/scim.py`); that bearer token, compared in constant time, is the only credential
those routes take, beside an org's own token on its host ([An org's own SCIM
token](#an-orgs-own-scim-token)). Loom refuses to start with one shorter than 32 characters,
and with SCIM set while sign-in is not SSO or auth is off, where a deactivation would refuse
nobody. A deactivation revokes outright every subject an SSO sign-in with the email could
reach, in any org, which ends their sessions and every token delegated from them, and
`loom.scim_users` refuses SSO sign-in with the email until a reactivation, which narrows the
revocations to tokens issued before it. SCIM's revocation of a subject is stored under its
own key (`revocation.SCIM_PREFIX`), beside the subject's own row, and every reader takes it
as it takes that row: the subject is revoked while either says so. SCIM writes only its own
key and an operator's `revoke-token` only the subject's, so neither undoes the other: an
operator's time-box or lift does not let a deactivated person in, and a reactivation does
not lift an operator's revocation. One shared key would make SCIM read, merge and repair the
operator's row around each write, and an operator's write landing in between could still
replace SCIM's or be replaced by it; the operator cutoffs (`CUTOFF_PREFIX`) are kept apart
for the same reason. A SCIM user's id is a UUIDv5 of its email, so it is a pseudonym, not a
secret: anyone who knows an address can compute its id. Keying it with the root secret would
change every id when that secret rotates, and the provider would find none of its users.

An enforced cell with SCIM on requires active provisioning; absence refuses a person. [Cell provisioning](cells.md#scim-and-sign-in-across-cells)
defines the closed exemptions, verified account ownership, complete ancestry and resource
bounds. `server/auth/jwt.py` (`authenticate_token`) adds that asynchronous decision after
synchronous cryptographic verification. Bearer authentication, `whoami`, health's admin
details, caller identity, dev service-account routes, the SCIM Groups JWT fallback, MCP
POST/session DELETE and tenancy middleware use that boundary, directly or through the
common bearer helper. Health remains public but omits denied or unavailable admin details.
That boundary decides in the token's own org. Another org decides a name of the token
as the account the token's org holds under it, and admits it only through an account of
its own that holds, verified, an address that account holds verified
([cells](cells.md#scim-and-sign-in-across-cells)). It admits the name only on a token
issued after the newest link of the person's password accounts in the token's org and
that link's margin, and refuses a name on a token with no issue time. The margin is one
second, the clock skew of a cutoff, the 30 seconds within which a link's write lands and
the longer of `grant_cache_ttl_seconds` and the decision's deadline, 66 seconds by
default: a process that did not write the link answers that long from a decision it read
before the link landed. A
platform-admin read that names no org
(`/v1/admin/audit.summary`, `budget.violations`, `consumers`, `events.tail`, and
`fleet.cost`, which takes none) reads the rows of every org, so it decides again in each
org it would read, through `authz.check_acted_for`, and leaves out the rows of every org
that refuses the person, as if that org held none. `fleet.cost` drops those rows before
it groups by org, agent or namespace, since an agent's or a namespace's name and cost are
that org's data too. Three listings keep to the same orgs: `bots.list` lists the bots of
those orgs, `revocations` leaves out the rows that name another org (an org admin
removal there, or a revocation of one of its end users, `<org>/user:<id>`) before its
limit and lists every row that names no org, and `workers.status` lists the repositories
of those orgs. A row of a registered bot (`sa:<name>`) or of one of its agents
(`sa:<name>:<agent>`) follows the org the bot is registered in, under its own key, an
operator cutoff's or SCIM's, and so does a row such a bot or agent revoked: a row is the
org's whose bot its key or its revoker names. An `sa:` subject that is no registered
bot's, such as a person's own token, names no org and is listed. A decision it cannot
read in one org answers 503 for the whole read, and so does a restricted set a diagnostic
cannot read in an org it reads; `workers.status` leaves its repositories out instead and
answers the rest.

What names no org and holds for every org is served or set only where every org of the
namespace directory, and on a cell every org the cell holds
([which orgs a cell asks](cells.md#the-tenancy-check-and-placement)), admits the person
(and with auth off, and with no org to ask). A worker's pass runs for every
org, so `workers.status` serves the text a pass wrote (`last_error`, `namespace` and the
strings of `last_outcome` and `detail`) to such a caller alone; any other caller, and
every token caller while the orgs or one decision cannot be read, gets each worker with
its state, its failure's class (`last_error_kind`), its counts and the numbers and flags
of its outcome, as `/v1/health` and `ops.health` serve them. The error's text is in the
server log, and the outcome's strings and the namespace are in `loom.worker_status` for
an operator with database access. A namespace's rate limit (`ratelimit.set` with
`namespace`) applies to the namespace of that name in every org, so only such a caller
installs or clears it: any other answers 403 `AUTH_INSUFFICIENT`, the same for every
name, and 503 while the orgs or a decision cannot be read. A subject's own revocation
and its operator cutoff (`/v1/admin/revoke_subject`) hold in the org they name, but also
refuse the subject's tokens of no one org, which act in every org, and hold in every org
for an `sa:` subject, so only such a caller writes them: any other answers 403
`AUTH_INSUFFICIENT`, the same for every subject and `issued_before` that are valid
(422 otherwise), in a body whose org is active here and admits the caller, with
nothing written, and 503 while the orgs or a decision cannot be read. An end user's
key, `<org>/user:<id>`, names its org, so it is decided in that org alone and revoked
alone, with no spelling of the directory. An `sso.adopt` that applies
without `keep_tokens` writes a cutoff that holds in every org for each owner it links, so
only such a caller applies it: any other answers 403 `AUTH_INSUFFICIENT`, the same for
every body whose org is active here and admits the caller,
before the plan is read, and the plan and an `apply` with `keep_tokens` answer as below.
A `revoke_subject` or an `sso.adopt` whose body names a suspended org that admits the
person answers 403 `ORG_SUSPENDED`, before the orgs are asked and with nothing written;
on a cell, the cell's other refusals of an org that admits the person (409 `WRONG_CELL`,
404 `ORG_NOT_FOUND`, 503) answer at that point too
([the tenancy check](cells.md#the-tenancy-check-and-placement)).
Every token of a bot registered with `platform_admin` holds the role in every org, so
`bots.create` with the flag registers it only for such a caller: any other answers 403
`AUTH_INSUFFICIENT`, the same for every body whose org admits the caller, before a key
is generated or a row saved, and 503 while the orgs or a decision cannot be read. A bot
without the role is decided in the org its body names and the org of a bot that holds
its name.

An account route that finds its row by a name the body gave, and its org from the row,
answers a row in an org that refuses the person as it answers a name nobody holds:
`bots.disable` answers `disabled: false`, `bots.provision_agent` the 422 of an unknown
bot, and `sso.unlink`, `sso.password_link` and `sso.adopt` naming no org act on the
accounts of the orgs that admit the person. `sso.unlink` and `sso.password_link` answer
as if the others held none. The plan of `sso.adopt` lists the accounts of the orgs that
admit the person and reads its skip reasons over them together; the reason that an
address already signs in with SSO is read across the deployment and names no org.
`bots.create` over a name such an org holds answers 403 and names the bot alone: a bot's
name is one across the deployment, so the create cannot answer as if it were free. Its
422 for a name or a token that another trust could take names that trust where the
trust's org admits the person, and no trust where it refuses. `sso.link` to an address
that another account names answers its 422 the same way: it names that account where the
account's org admits the person, and the address alone where it refuses, since an address
is one across the deployment. A call whose body names the org answers that org's 403, the
same whether the row exists.

Suspension refuses calls made in an org. A platform-admin read that names no org is a
call in no one org and keeps the rows of a suspended org that admits the person; the
same read naming that org is a call in it and answers 403 `ORG_SUSPENDED`.

`verify_token` remains synchronous; OAuth revoke uses it only to end an existing credential,
so provisioning refusal or outage cannot prevent logout or grant read/write authority.

Loom stays the authorization server for every client (the dashboard, `loom login`, MCP
clients); the provider authenticates the person, and confers nothing but `platform_admin`
through `LOOM_OIDC_PLATFORM_ADMIN_GROUP`. The OAuth server:

- accepts only https, loopback-http or app-scheme redirect URIs;
- binds codes to client, redirect and PKCE S256;
- stores codes, refresh tokens and device codes only as hashes, user codes keyed with
  the server secret, and the provider's refresh token sealed
  (`server/core/secrets_at_rest.py`);
- binds each refresh to its client; a refresh honours revocation, re-checks that the
  account is active and re-derives its roles.

**Sessions.** Each sign-in starts a session family. Its access tokens (one hour) carry the
family as their `sid` claim, and its refresh tokens rotate within it. Ending the session
ends every token of it: on logout (`/oauth/revoke`), when the provider refuses the user at
a refresh, and when a spent refresh token, code or device code comes back (RFC 9700 reuse
detection). A spent credential coming back means a copy is in other hands, or a client
lost the answer that spent it; rotation cannot tell the two apart, so it does what is safe
for both: the session ends, and its owner signs in again. That verdict reaches no further:
tokens minted from a `loom login` or dashboard SSO session, the person's other sessions and
the subject are never touched by it (a third-party MCP client's minted tokens end with its
session, below), and nothing automatic writes a subject-wide revocation (which could
replace an operator's outright ban). A subject revoked outright is issued nothing.

**How a session ends.** The family's key in Keeper (below) moves one generation past its
current refresh token and records when the session ended. That move is never undone, so the
key refuses every refresh token of the session for as long as one could live. A revocation
of the family in `loom.revoked_tokens` stops its access tokens. It lasts about a day: the
longest an access token can live and the clock leeway, both at their setting caps, plus the
clock skew between replicas, a device grant put back and redeemed late, and an issue in
flight. When the key cannot be ended, the revocation lasts as long as the refresh tokens
can (30 days). A key that reads as absent is created ended: a code or device grant
presented again while its first issue runs ends a key that is not there yet, so that issue's
refresh token never becomes current and is never handed out, and a read a moment behind
Keeper meets the key in the insert and reads it again. A key a replay creates lasts as long
as a refresh token can. One an access-token logout creates lasts as long as the revocation,
which covers a session that never had a key (dashboard SSO). Ending the key revokes the
identity provider's token that the session's current refresh token holds, so a client that
never comes back leaves no live provider token. A refresh that fails or is cancelled after
the provider rotated its token, in a session ended meanwhile, revokes the rotated token when
it puts its refresh token back. While a token of the session may still verify, a credential
of the ended session writes the revocation if it is missing (the first end answered 503) and
revokes the provider token it holds. Once the provider accepts a revocation, a mark in
Keeper records it, so a client retrying a dead token, or a second path that ends the
session, calls the provider no more. A call the provider refused or never answered leaves no
mark, and the next path asks again. Later the key answers alone, with no write and no call
to the identity provider.

Tokens delegated from a session of Loom's own sign-in (`loom login` and the dashboard's SSO
sign-in; the access token's `fps` claim) are not clipped to the session's hour, and they
outlive logout. Every one is saved to the person's token list, where they see and revoke it,
and lasts what they asked for (blank 90 days, 0 never). A session a third-party MCP client
holds is not one: what it mints ends with its access token at the latest, and at once when
the session is revoked (the session is one of its `parents`), so disconnecting the client
ends its reach. Any other parent bounds its children by its own expiry. Under OIDC each
refresh checks local provisioning before spending the provider's refresh token, so a user
deactivated there loses their sessions within the hour. On a cell that requires SCIM
provisioning that check carries the address the session signed in with, and a refresh is
refused, with its refresh token retired, once no active account of the session's owner
names that address. A deactivated user's machine tokens are not re-checked at the provider:
offboarding, or a session found stolen, revokes them (by subject, or each from the owner's
service-account list). A revocation of a token that never expires lasts as long as the table
can hold a row (2105). A provider that issues no refresh token gets no Loom refresh token. A
session's refresh tokens roll: each refresh lasts 30 days from itself, so a session used at
least monthly does not end on its own, and a password change does not end it; under OIDC the
provider's own session limits apply at every refresh. A stolen access token can mint machine
tokens, listed ones that never expire included, without touching the refresh token, so
replay detection only covers a stolen refresh token; the owner sees and revokes them in
their list.

**Each credential is spent exactly once.** What a sign-in spends or moves lives in
`loom.oauth_signin_state`, a KeeperMap table, or a Postgres table under the Postgres
authority (`server/auth/claims.py`), one key each: a code, a device grant, the id of each
session's current refresh token, an MCP approval awaiting its click, and a single-use mark
for each finished IdP round trip. Every change is a compare-and-set, a strict-mode Keeper
write (under Postgres, one `UPDATE` conditioned on the value) applied only while the key
still holds the value the request read: spending a refresh token swaps its session's key
from that token's generation and id. Of two requests presenting it one wins; the other is
told to retry, and its retry finds a later generation, which proves the token spent: a
Keeper read may lag behind but never runs ahead, so nothing short of a later generation is
taken for a replay. A spend left unfinished for two minutes (its process died before saving
the next token, so none was handed out) is taken over by the next presenter of that token,
one of them by compare-and-set. The guarantee is the store's, Keeper's or Postgres's, not a
lease's: no timing or replica lag can let two requests through. Codes and device grants are
the key's value itself; a refresh token's grant is a `loom.oauth_state` row written before
the token is handed out and read with sequential consistency (from Postgres under the
Postgres authority). Each key carries its credential's expiry and is swept once it passes.
Starting a sign-in writes nothing on the server, so every key is created by a credential (an
authenticated callback, a device sign-in start, a code) or by a sign-out, and expires with
it. Sign-in starts are limited per address (an IPv6 /64 counts as one), and the table's key
limit is the backstop: past it new sign-ins answer 503 and `/v1/health` reports
`oauth_signin_state_full` ([the limit](../operations/sso.md#in-clickhouse-keeper)). Under
the Postgres authority the table has no key limit: the device sign-in start, the one key
written before anyone has vouched for the person, is bounded across the deployment instead,
and past the bound answers 429 ([the
bound](../operations/sso.md#under-the-postgres-authority)). When Keeper fails mid-change,
the change is undone before the client is told to retry, so its retry is not taken for a
replay; a session's end is kept, since another request may already have acted on it. A
refresh token without a family is refused, so its owner signs in again.

The OIDC-verified email is carried explicitly through resolved sign-in, consent, codes,
device approval and refresh grants. `verified_email` is optional session metadata in the
Keeper record and `loom.oauth_state` (`String DEFAULT ''`). A build without the field can
read the record and drop it on rewrite; the receiving build treats omission as empty and
checks the actual subject and accounts, never a guessed email or a verification exemption.
With single sign-on off, a refresh of a grant that came through no org connection and
carries a verified email is refused, as one that holds an identity provider token is: the
session signed in through single sign-on, and nothing vouches for it.
The held compare-and-set value remains the exact raw value read. A local provisioning
outage uses the existing refresh put-back path, preserving the same token, family and
current sealed upstream credential. Account activity and roles are still rechecked, so
stored email metadata cannot revive a released account. These auth rows hold no memory
content; their expiry and erasure classification do not change.

**The IdP round trip is bound to its browser.** What the callback needs (the nonce, the
PKCE verifier, where to send the result) travels sealed in an HttpOnly cookie of the
browser that started the sign-in, never stored on the server. The callback finishes a
sign-in only with that cookie, once: its state is marked used in Keeper. The callback URL
alone (from a log, browser history or a screenshot) finishes nothing. The cookie is scoped
to `/oauth/callback`, not `__Host-`, so it is not sent on every request; a site on a
sibling subdomain can therefore plant its own sign-in for the victim to finish. The
dashboard's tab nonce (below) makes such a sign-in ask before it takes effect; for the MCP
connect and device sign-ins, which it does not cover, serving Loom on a host of its own
rules it out.

**An org host's sign-in is bound to its browser twice.** The deployment's provider calls
back on the cell host only, so a sign-in an org host starts runs its round trip there and
is handed back ([cells](cells.md#platform-sign-in)). The org host keeps the sign-in sealed
in its own host-only cookie with a random binder; the cell host's round trip carries only
the binder's hash, and its result waits on the server under a ticket that the org host
redeems once, only with the cookie whose binder hashes to it. Neither the ticket nor the
callback URL finishes anything without the browser that started the sign-in. The hash is in
the cell host's URL, so whatever records that URL, such as an access log outside Loom, can
copy it. A copy lets another person's round trip leave a ticket for their own email that the
starting browser's cookie redeems, if they get that browser to open the ticket's URL while
the cookie lasts: at most `PENDING_TTL`, and no longer once that browser finishes its own
sign-in. The shared host's org chooser under `oidc_jit_org_mode=personal` works as the link
offer does: its list stays on the server, the browser holds a `SameSite=Strict` binding, and
a post naming an org it did not list, a second post or a post without the binding is
refused.

**A domain join needs both the domain and the provider's authority over it.** Under
`oidc_jit_org_mode=personal` a first sign-in at a mail domain an org verified joins that org
([cells](cells.md#platform-sign-in)). The org proves the domain by a DNS TXT record whose
value is an HMAC of the org and the domain under the root secret, so another org cannot
reuse it, and one org holds a domain. A verified email alone is not enough: a provider can
verify a consumer account made under a work address, and that account outlives its owner's
job. So by default (`oidc_domain_authority=hd`) the ID token's `hd` claim must also name the
email's domain, which only the domain's own administration sets. The joined account gets its
own namespace and no grant on the org's others. Public mail domains are never claimed or
joined.

**The dashboard's hand-off is bound to its tab.** The sign-in gate starts SSO as
`/oauth/sso?n=<nonce>`, with a random nonce it keeps in that tab's session storage. The
server seals the nonce into the sign-in's cookie and lands the token at
`/me?n=<nonce>#token=<jwt>`. The dashboard stores a token without asking only when its
nonce is the one the tab kept (used once, for ten minutes), or when the server's answer
for it names the account already signed in (the token's own claims are unverified and never
decide); any other token, a planted sign-in's or a link's, waits for the person to confirm
the account the server names, and is checked again after the confirmation. The page's
Cross-Origin-Opener-Policy ([response headers](#response-headers)) keeps a page that
opened it from navigating it while it is away at the identity provider. A page load at
`/me?sign_in=sso`, which starts SSO without a click on the gate, is honoured only when a
Loom page asked for it: the dashboard page tells the gate whether the load's
`Sec-Fetch-Site` is `same-origin` (or, from a browser that sends none, whether its
`Referer` has Loom's public origin), so another site cannot start a sign-in whose token
the tab would store unasked.

**A revocation that cannot be written is owed.** When ending a session cannot write
`loom.revoked_tokens`, a `revocation_owed` row in `loom.oauth_state` stands in for it for
30 days, the longest a session revocation lasts: the process that wrote it refuses the
session at once, and the revocation snapshot every process loads (at boot and on its
refresh cadence) counts the family as revoked, after any restart. A refresh asks storage
itself whether its session ended, so it never waits for a snapshot. When neither write
lands, the request is answered 503 `temporarily_unavailable`, never a final
`invalid_grant`.

OAuth answers carry `error` and `error_description` at the top of the JSON body (RFC 6749
§5.2, RFC 8628 §3.5).

**Device grant** (RFC 8628, `server/auth/device.py`). `loom login` gets a device code and
an eight-letter user code (20 letters, about 2^34.6) that both live ten minutes. Approval
happens on a page shown only after sign-in. The page names the code, the requesting
address and the time, and it needs a click. It carries a one-time ticket bound to that
signed-in user, so a forged cross-site POST approves nothing, and it cannot be framed.
Wrong codes (10 per address per 15 minutes) and new device grants (30) are counted across
replicas (`loom.auth_attempts`); polls (one per interval, else `slow_down`) are paced per
process.

Whoever approves a user code first decides the grant, as RFC 8628 §5.4 warns. Two people
signing in with one code end it for both, but someone who saw the code (a screen share)
and approves before its owner signs the terminal in as themselves. The owner, entering the
code or coming back from the provider, finds it already used and is told to run
`loom logout`, and `loom login` prints the account it signed in as.

**Bots and CI** (`server/auth/machines.py`, `loom.machine_identities`). A bot is
registered by an operator or a platform admin with the namespaces it may use, and proves
itself at `/oauth/token` for a service-account token of an hour, or of the bot's
`max_access_token_s` (60 s to a day, set at registration) when shorter, unless its request
asks for another `expires_in` up to that maximum: with a key, by a client assertion it
signs (RFC 7523 `private_key_jwt`: issuer and subject its name, audience this token
endpoint, at most five minutes long, its `jti` spent once in Keeper, ES256, RS256 or EdDSA
only), or as a CI job, by token exchange (RFC 8693) of the OIDC token its platform issued
for the run, checked against the registered issuer's keys (fetched only for a registered
issuer), the audience and every registered claim. A CI token may be exchanged again while
it lives (every client of the job, each renewal), and the token issued never outlives it.
A CI trust must name at least one claim: any job on a platform can ask for any audience. A
token is issued as of the moment before the bot is read, so a disable landing during the
exchange still cuts it off.
An exchange whose subject token verifies is counted, before an agent's namespace is made,
against its trust (`LOOM_WORKLOAD_EXCHANGES_PER_TRUST`, 50,000) and, for a trust with an
agent claim, its agent (`LOOM_WORKLOAD_EXCHANGES_PER_AGENT`, 300), per 10 minutes, as rows
of `loom.auth_attempts`, so the limits hold across replicas. A trust without agents is one
workload (every job of a repository shares one `sub`) and counts only against the trust.
Past a limit the exchange is refused with 429 `temporarily_unavailable` and
`Retry-After: 60`; a process with no free check slot answers 503, retryable. A token that
fails verification counts nowhere, so a caller without the issuer's key cannot spend a
trust's budget, and an agent's loop cannot spend the trust's beyond its own limit: an
exchange refused at the first count is not recorded, and one recorded then refused at its
recount (renewals of one agent racing, on any replica) is released under every gate it was
counted under with an `.ok` row, as a sign-in is.
Disabling a bot refuses later proofs and revokes its tokens; no refresh token exists to
outlive it. No revocation waits for a token's expiry: a subject's revocation, a cutoff and
a parent's revocation refuse a token by its subject and issue time, and are kept for good
(or until an operator's own `--expires-at`), so a day-long token ends with them; only
`/oauth/revoke`'s row for one token lapses, at that token's own expiry. The cutoffs an
operator action writes (a bot replaced or disabled, an account adopted) sit in their own
revocation row beside the subject's, so an outright revocation written at any moment is
never replaced by one.

**Agents of one trust** (`server/auth/agents.py`). A workload trust with an agent claim
issues each agent its own subject, `sa:<trust>:<agent>`, and namespace, `<trust>-<agent>`:
the claim's value is used as given (lower-case letters, digits, `-`) or refused, never
rewritten into another agent's name. The namespace is made on the agent's first exchange
under the account's claim, tagged `machine:<trust>`, and only a namespace carrying that tag
is ever reached: an agent claim cannot name a person's namespace, another trust's or a
released one, and the org is the trust's. A trust takes no workload token living longer than
its `max_token_s` (default an hour), makes at most `max_agents` agents, and must name one
claim with an exact value beyond `iss`, `aud`, `exp`, `iat`, `nbf` and `jti` (alone, or a
prefix, they take every token the issuer signs for Loom). Two trusts of one issuer that one
token could meet, either telling agents apart, are refused at registration. An exchange that
names no client takes the one trust the token meets; while a trust that could also meet it
cannot fetch its keys, the answer is to retry, never the other trust. An
agent's namespace carries no email, so no sign-in by email ever resolves to an agent. An
agent's token names the trust as its parent subject, so the trust's disable cutoff ends
every agent's. The trust's issuer is trusted for every agent name it signs. An agent's
namespace is provisioned as an account is: its row names its one owner, the agent, and that
owner's grant follows; a later exchange writes the grant only if it was never written, under
the grant's claim, so one revoked since stays revoked. A person reaches an agent's memory
only as any namespace's: granted by its admin, or by joining.

An agent's token also names every active namespace of the trust's org that its subject holds a
live grant on (`agents.with_grants`), at the grant's role but never above writer, so an agent
cannot pass on admin over a namespace it was lent. They are added by name until the next would
take all the token's namespaces, its own and the trust's included, past
`agents.TOKEN_NAMESPACE_BYTES` (4,096 bytes, each name counted as it is written in `namespaces`
and `ns_roles`), so the token stays within a proxy's 8 KB header limit with a 4096-bit signing
key, at the longest and the shortest names alike. An agent trust whose shared namespaces would
not leave room for an agent's own is refused at registration. A grant reaches an agent's next
token; a lower or revoked one caps its claim at once (`authz.claim_cap`), on other servers
within `grant_cache_ttl_seconds`. Agents lend to each other through `grants.share_agent` and
`grants.unshare_agent` (`server/identity/app/agent_shares.py`): the caller must be an agent,
the namespace its own and the grantee an agent of its trust, at viewer or writer, and a
namespace the grantee's token does not name yet within that budget (one it names already, the
trust's or lent before, only has its role raised; two shares at once can both pass it, and the
token then names those that fit, by name). A share gives the grantee only what the lender
already reads, so a compromised agent gains nothing by it; which agent may read which is the
control plane's decision, made by calling as the lending agent. A share never lowers a grant
nor writes over one someone else made, and an unshare revokes only a grant the calling agent
made, each checked on the row read under the grant's claim, so an agent never takes over or
undoes an admin's grant. A share is refused while its namespace is restricted, since an agent's
token is writer there and a restricted read needs a grant an admin chose to give; a share made
before the namespace was restricted stays until the agent or an admin revokes it. A keyed bot's
token names only its registered roles.

**An org's model calls switched off** (`server/llm/customer.py`). An org admin's
`org.set_model_calls` (`loom.org_model_calls`) stops every model request for the org's data:
each send point refuses a call for a switched-off org (403 `MODEL_CALLS_DISABLED`) before
anything is sent, and background jobs leave the org's work queued. The server that took the
change applies it on its next call, every other within
`LOOM_MODEL_CALLS_POLICY_REFRESH_SECONDS`; an older build ignores the switch. It fails
closed: a process whose copy of the switch is older than
`LOOM_MODEL_CALLS_POLICY_MAX_STALE_SECONDS` refuses every model call for an org until it
reads it again. An org admin reaches only its own org's switch. A platform admin's lock
(`"locked": true`, settable only by a platform admin) stops the org's admins from switching
it back on or unlocking it, never from switching it off. Offboarding is manual: a
platform admin switches the org off locked, and the org's cached query vectors expire after
30 days. Changes to one org's switch are serialized, so an org admin's write never carries
an old lock state over a new one.

**Unauthenticated routes.** Sign-up and password sign-in are rate-limited
(`server/auth/attempts.py`) per client address (the connection's peer, which uvicorn
replaces with the `X-Forwarded-For` client only when the peer is in
`LOOM_TRUSTED_PROXIES`), and sign-in also per identifier. An unknown account costs one full argon2id
hash, like a wrong password. Attempts are rows of `loom.auth_attempts` (the kind, an HMAC
of the key keyed by the root secret, the time; a 1-day TTL), so the limits hold across
every process of the deployment and a database reader cannot recover an address by
hashing them all. Both counts read with sequential consistency, so a process sees the
attempts another replica recorded a moment ago. A sign-up is counted before it is admitted. A sign-in is recorded and
recounted before its password is checked, under its identifier and its address, and
released once it succeeds or its check fails to run, so a concurrent burst across
processes reaches the check at most the limit's number of times (10 per identifier, 50 per
address, per 15 minutes). An attempt's row carries the ClickHouse server's time, the clock
its window is counted on: an admission the time its count read, which its release repeats,
so the two leave the window together, and a failure recorded alone the server's time of the
write. What a refused attempt costs is bounded per process: a key seen over its limit is
refused for 10 s without a query, at most `LOOM_AUTH_ATTEMPTS_CONCURRENCY` (8) checks
run at once (past it a caller waits a second, then gets 429 with `Retry-After: 1`), and
attempts are waiting async inserts, so a burst shares parts and cannot take the
ClickHouse pool every route uses.

Under the Postgres authority the attempts are counts in Postgres instead, one row per kind,
hashed key and 10 seconds, read and raised on the Postgres clock and deleted once past the
longest window their kind counts over (`server/auth/pg_attempts.py`), and the rows keys with
no attempt in the window may write are bounded per kind: such a key spends one of
`LOOM_AUTH_ATTEMPTS_NEW_KEYS_PER_WINDOW` admissions per window, counted across processes in
`loom.auth_attempt_slots`, and past the bound it is refused with 429 while a key that made
an attempt within the window is counted as before ([storage layout](storage-layout.md)).

That bound trades availability for a strict limit on the rows unauthenticated traffic
writes. A key holds a row only while its last attempt is inside its kind's window (15
minutes for a password or OIDC sign-in), so a person who has not tried within it is a new
key too: while a kind's bound is spent, every such attempt is refused, theirs included, for
every org of the deployment. About 550 attempts a second from keys not seen in the window
(distinct addresses or IPv6 /64s for an address-keyed kind; distinct identifiers from about
10,000 /64s for `login.identifier`, as each /64 may make 50 sign-in attempts a window) keep
that kind refused for as long as they last. `/v1/health` reports `auth_attempts_full`; a
per-network rate limit at the proxy in front of Loom, or a higher
`LOOM_AUTH_ATTEMPTS_NEW_KEYS_PER_WINDOW` (read live), is the remedy. ClickHouse-only has no
such bound, and so neither this refusal nor a limit on the rows such traffic writes.

### An org's own sign-in connection

Under the Postgres memory authority an org's admin connects the org's own OIDC identity
provider with `org.sso.set` (rows of `loom.org_oidc_connections`,
`server/auth/org_connections.py`); `org.sso.get` lists them and `org.sso.delete` removes
one. The client secret is sealed at rest, resealed by `loom secrets reseal`, and never
answered, logged, replayed or written to the audit row. At most one connection of an org is
enabled, and an enabled one names an admin group: it closes the org's other ways in, so
without one nobody could sign in able to change it. A change keeps every field it leaves
out. The issuer must be https at a public address, and is not the deployment's own; each
later call to its discovery, keys, token or UserInfo endpoints is vetted the same way
(`webhooks.pinned_target`) and ends within `LOOM_IDENTITY_PROVIDER_TIMEOUT_S`, its reply
read included; the reply is taken only uncompressed and read up to 1 MiB. With ClickHouse
alone there is no table, `org.sso.*` answers 409, and sign-in is the deployment's as before.

A connection serves only with org hosts on (`LOOM_ORG_HOST_SUFFIX`), since its provider
calls back on `https://<org>.<suffix>/oauth/callback`, and on a cell that requires SCIM
provisioning for every person only while the org holds a live SCIM token of its own
([below](#an-orgs-own-scim-token)), whose SCIM provisions the people the connection signs
in. While one serves:

- the org host is the org's OAuth issuer, and its sign-in, device and connect pages start
  at the org's provider;
- the org's other ways in are closed: password sign-in, self-signup, set-password links,
  agent claims and password invites are refused in the org (`org_connections.sso_only`);
- a sign-in through it reads and writes only the org's accounts and links, confers no
  platform role, and carries the org's admin role when the ID token's `groups` lists the
  connection's admin group, else the connection's role (viewer or writer). A first
  sign-in whose verified email is at an admitted domain gets an account in the org, tagged
  `org-sso`, whatever the deployment's JIT settings;
- the deployment's own provider reads past every account and link a connection made and
  every row of the org (`sso_links.reach`), so neither captures nor blocks the other's
  sign-in. `loom sso adopt` still skips an email that an SSO account or a link of the org
  names, unless the connection made it: the deployment's provider reaches that account again
  once the connection stops serving. For an email that only orgs with a serving connection
  name, the plan's reason advises no password link, which would leave that provider reaching
  two accounts for the email.

A session started through a connection keeps its id and issuer and refreshes at that
provider. Its role at a refresh is the lower of the role it held and the connection's role
now, and the admin role lasts only while the refreshed ID token still lists the group, so a
refresh never raises a role. Once the connection is disabled, deleted, or points at another
issuer, or connections stop serving, its sessions end at their next refresh with no call to
any provider. A session the org's people started another way before the connection served is
refused at its next refresh with "sign in again". A sign-in in flight finishes, at its
callback and at a link or consent page after it, only at the connection version it started
at. A device approval after the callback checks only that the same connection still serves
at the same issuer, so a role the connection lowers in between holds from the session's
first refresh.

Each process keeps an org's rows, the set of orgs with an enabled connection and the set of
orgs holding a SCIM token for at most `LOOM_ORG_IDENTITY_CACHE_S`, so a change reaches every
process within it. A set that could not be read again within that bound answers 503 rather
than reopening a closed way in.

### An org's own SCIM token

Under the Postgres memory authority, with org hosts on, an org's admin issues the org's own
SCIM token with `org.scim.issue` (rows of `loom.org_scim_tokens`,
`server/auth/org_scim_tokens.py`) and revokes one, or every one, with `org.scim.revoke`. The
token, `lsco_` and 64 hex characters, is answered once, with the SCIM URL on the org's host.
Loom stores only its SHA-256, which is its `token_id`. An issue's audit row records that id and
never the token, and a revoke's `revoked`, how many live tokens it revoked, and the id the call
named, `null` where the org holds no token under it, live or revoked: a token's 64 hex
characters read as an id. The SCIM routes take the token on the org's host alone: on any other
host, the deployment's own included, it is refused 401 as any unknown bearer is. An org with no
host on the server, such as one whose name is reserved or is not a DNS label
(`org_host.serves`), is refused 409 by `org.scim.issue`, and no reader looks for the
revocations of an org whose name is not a DNS label. Each request reads its row, so a revoked
token stops at once on every process. With ClickHouse alone there is no table, both ops answer
503 `ORG_REGISTRY_UNAVAILABLE`, and SCIM takes the cell's token alone.

A request with an org's token reads and writes only that org's SCIM users: rows of
`loom.scim_users` under the org, each id a UUIDv5 of the email under a namespace of the
org's, so one email has another id in each org and in the cell. A find, a page, a read, a
change or a delete never reaches another org's user or the cell's, and the groups routes
answer the token an empty list, as they answer the cell's. A deactivation or a delete
revokes the subjects the email reaches in that org alone, outright, under the kind
`org_scim` keyed `<org>/<subject>`, where the first `/` ends the org, as a DNS label holds
none. It stops their connected accounts in that org and revokes the tokens they made there.
Every reader of a subject's revocations for that org takes the row as it takes the subject's
own (`revocation.scim_org`): the token check, which compares it with the token's org
(`jwt._check_org_scim`) as it compares an org admin removal, and the sign-in, invite,
acted-for, steward, copy rule and source checks. The same subject name in another org is
another account and is untouched. A reactivation narrows the revocations to the tokens
issued before it, as the cell's does. The cell's token keeps its users under org '', and its
deactivation still reaches every org.

A person decision for an org reads the cell's users and that org's own, never another org's,
and an inactive or deleted user in either refuses: neither scope lets back in whom the other
deprovisioned. On a cell that requires provisioning for every person, an email is
provisioned by the cell's active user, or by the org's own active user while the org holds a
live token. So an org's first token refuses no one the cell provisioned, and once its tokens
are all revoked its active users admit no one while its inactive ones still refuse. Without
required provisioning, an email the org deactivated is refused in that org alone, a first
sign-in that would create its account there included. Each process keeps the set of orgs
holding a live token for at most `LOOM_ORG_IDENTITY_CACHE_S`. An org's deletion deletes its
tokens and its SCIM users.

### An org's own end-user issuers

Under the Postgres memory authority an org's admin registers the org's own end-user token
issuers with `org.issuers.set` (rows of `loom.org_token_issuers`, one per org and issuer,
`server/auth/org_issuers.py`); `org.issuers.get` lists them and `org.issuers.delete` removes
one. A token whose `iss` is none of Loom's own, the trusted and the platform end-user
issuers (`LOOM_JWT_END_USER_ISSUERS_JSON`) and whose `org` claim names one org verifies only
with an enabled issuer of that org for its `iss`, as a platform issuer's end-user token does
(`_verify_end_user`): RS256, a key of the row's `jwks_url` by `kid`, and an `aud` among the
row's `audiences` (`LOOM_JWT_AUDIENCE` when it lists none). An org's issuer signs for that
org alone, so its token naming another org is refused, and so is one on another org's host.
Several orgs may register one issuer; its token verifies only with the keys at the
`jwks_url` of the org it names.

A write refuses three things: an issuer the deployment already accepts, so a row never
widens Loom's own, a trusted or a platform issuer; a `jwks_url` that is not https at a
public address; and a new issuer of an org that has 20, so one org's rows and key sets stay
few in every process. Each key fetch is vetted again and bounded as a sign-in connection's
calls are (`server/auth/issuer_keys.py`), and a federated key (`LOOM_JWT_PUBLIC_KEYS_JSON`)
served there verifies nothing. A cell cannot see another cell's issuers: behind a router a
token of an issuer another cell accepts goes to that cell, which refuses it, so a row naming
such an issuer verifies nothing.

Each process keeps an org's rows and the set of orgs with an enabled issuer for at most
`LOOM_ORG_IDENTITY_CACHE_S`. A token naming an org outside the set is refused before any row
is read, so tokens of made-up issuers and orgs cost no store read, and a change made
anywhere, a disable or a delete included, reaches every process within that bound. A set or
rows that could not be read again within it answer 503 rather than honour a removed issuer.
With ClickHouse alone there is no table, `org.issuers.*` answers 409, and the token path
reads no store.

Behind a router no cell lists an end-user issuer: the router sends a token of an issuer no
cell lists to the cell its `org` claim is placed on ([cells](cells.md#the-router), rule 3),
which verifies it and refuses an org it does not hold.

#### Required claim conditions

One service often signs tokens for several applications, and the signature alone does not
say which one a token was issued to. An issuer's `required_claims`, on an org's row
(`org.issuers.set`) or on a platform issuer's entry in `LOOM_JWT_END_USER_ISSUERS_JSON`,
map up to 16 claim names to the value each token must carry: exact, or a prefix when it
ends in `*` (`server/core/star_patterns.py`, the matcher a workload trust's claims use too).
In `server/core/claim_conditions.py`, a list claim meets a condition when one of its elements
does, a string, boolean or integer is compared by its JSON spelling, and a missing claim
meets none; a bare `*` is refused, since any value would meet it. Each name and value is at
most 256 characters.

The conditions run last in `_verify_end_user`, after the signature, issuer, audience,
expiry, end-user shape and revocation checks, so a token refused for any of those reasons
is refused for that one and the conditions tell nothing about it. A token that misses one
is refused 401 with `reason: authorized_party` on HTTP (`detail.reason`) and on MCP
(`error.data.reason`, and the challenge's `error_description` starts with the reason),
whichever claim names the application (`azp`, `client_id`, `appid`); it is counted in
`loom.auth.refusals{reason="authorized_party"}` and logged with the issuer, the org and the
claim's name, never a value. An org's row whose stored conditions cannot be read refuses
every token of the issuer with 503 `AUTH_UNAVAILABLE` until a set replaces them, and lists
them as null. A platform entry with a bad value refuses the boot.

`org.issuers.set` refuses conditions outside these limits with 422 before anything is
written. An older build ignores the column and would accept a token the conditions refuse,
so a set that names any answers 503 `rollout_incomplete` until every live process runs
migration 268 (`ISSUER_CONDITIONS_MIGRATION`,
[rolling upgrades](rolling-upgrades.md), rule 473); leaving the field out keeps the stored
conditions, and `{}` clears them. The audit row names the claims and not their values. The
values name applications, not people, and are deleted with the org.

### The one user

With auth off a call carries no token, and an op that a signed-in server answers only for
a named caller has no one to name. On a single-user server only this machine reaches
(the single-user identity provider, a loopback `LOOM_BIND_HOST`, `LOOM_LISTEN_HOST` unset
or loopback, `LOOM_PUBLIC_BASE_URL` empty or loopback, and `LOOM_TRUSTED_PROXIES` and
uvicorn's own `FORWARDED_ALLOW_IPS` empty or naming only loopback addresses), a call
without a token acts as the one user, subject `you` (`server.auth.single_user`), when it
arrived on a loopback address of this machine. That address is the connection's own (the
ASGI `scope["server"]`), so a server started by hand with `uvicorn --host 0.0.0.0` and
no `LOOM_BIND_HOST`, which the settings take for a loopback one, answers a caller on its
LAN address as no one:

- On every transport, the user forks a procedure, copies a memory between namespaces
  (`memory.copy_to`, `memory.cross_promote`), saves and runs copy rules, opens a
  correction, and is named the creator of a knowledge source, the administrator of a
  tracker source's namespaces, and the actor of a setting change.
- The decisions a signed-in server takes from a person (publishing a skill, accepting a
  proposal, promoting a curator draft, reviewing a stewarded item, accepting a
  correction's plan, verifying a memory as `human:`, by default or by naming
  `human:you`) are the user's only over the HTTP op transport (the dashboard, the CLI,
  the SDKs) from a loopback peer address. That address is the connection's, as uvicorn
  reports it: it applies an `X-Forwarded-For` only from a peer it trusts as a proxy, and
  every such peer is loopback here, so a header can name another host and never this
  one. Over MCP these decisions are refused, so an agent that has only its tool
  connection cannot approve what agents wrote. The user verifies only as `human:you`:
  another `human:` actor names a person who is not there.
- What the user does is recorded under `human:you` only from that same HTTP call. Any
  other call without a token is the user's agent: a correction it opens, a copy it makes
  and the proposals of a copy rule run it starts are recorded under `process:you`, as a
  token that stands for no person writes as `process:<subject>`, and a decision that
  needs no person (rejecting or archiving a skill, rejecting a proposal or a candidate)
  is taken and recorded as any call without a token is, naming no one.

A skill publish, a proposal acceptance and a correction's acceptance need a reviewer
independent of the authors. For the first two an author decides their own work only on
their own call (a person's own token over the HTTP op transport) where the namespace's
review rule is off; an MCP call, a service account and a token made from another token
need an independent reviewer under either rule
([who decides a proposal](#who-decides-a-proposal)). The transport is the only line
between a person and an agent holding their token: an agent that runs the CLI with the
person's own token makes the person's own call, so a namespace that must keep agents from
deciding their own text sets `independent`. One person cannot be independent of themselves,
so for the one user that test is waived (`Reviewer.independent_of`), with what serves only it: a skill revision's
contributors, a proposal's proposer and the unknown proposer of a proposal written
without a token, a correction's opener and the filers of the reports its plan rests on,
and a report that cannot be read. The reviewer's admin role is not read either: sign-in
off admits every call. The hash of the text read, a revision's origin check and a
required suite's checks still apply, and each audit row of the decision says
`single_user: true`. Any process on the machine that calls the HTTP port decides as the
user, as it can already write the memories and procedures agents load.

A relay on this machine that reaches the port over loopback without adding an
`X-Forwarded-For` makes every caller it carries a loopback peer, and so the user. The
settings above cannot see such a relay, and these are the cases:

- A port forward: `ssh -R`, `socat`, an editor's or a cloud workspace's forward.
- A reverse proxy on this machine that does not append the client to
  `X-Forwarded-For`.
- A container that reaches the host's loopback through `host.docker.internal` (Docker
  Desktop, OrbStack, Lima): its calls arrive as loopback peers.

The frontend's dev server (`npm run dev`, `frontend/vite.config.ts`) adds the header, so
a caller that reaches `vite --host` from another host is that host to the server while
`LOOM_TRUSTED_PROXIES` includes `127.0.0.1`, its default; otherwise uvicorn ignores the
header and that caller is the user. An operator who runs a single-user server does not
forward its port, and runs no container on the machine that should not act as the user.

On any other server (sign-in on, a bind, listen or public address others can reach, a
trusted proxy beyond loopback, a call on a local address other than loopback, a call with
a token) none of this applies and these ops refuse a call without a person. That
includes the container stack (`compose.yaml`, the image), which publishes the port on
loopback but listens on `LOOM_LISTEN_HOST=0.0.0.0` inside the container, where every
peer on its network reaches it: it runs as plain auth off, and the person's decisions
need a server listening on loopback (`loom serve`, `make server`). The dashboard offers
the decisions only on a page this machine loaded from a single-user server it alone
reaches (`window.__LOOM_SINGLE_USER`).

### A path the one user names

`code.repo.add` and `code.repo.remote_branches` take a path on the server's disk from
one caller: the one user, on a call over the HTTP op transport from a loopback peer,
and only under a directory `LOOM_CODE_LOCAL_ROOTS` lists
([adding a checkout](../features/code-index/repositories.md#a-checkout-on-a-single-user-server)).
The reasons, and what bounds the read:

- **Why only the one user.** A path names a file tree of the machine the server runs
  on. On a server with members, a member who could name one would have the server read
  another tenant's checkout, or its own disk, into an index that member reads. The one
  user already reads that disk. Every other caller (a call with a token, a server with
  sign-in on, one bound, published or proxied beyond this machine, a peer that is not
  loopback, a transport with no HTTP peer) gets the one refusal every server gives a
  path, that a repository must use HTTPS or SSH, before the server resolves, stats or
  opens anything: the answer does not say whether a path exists, or that this server
  takes paths (`repo_admin._named_remote`).
- **Why only under a listed directory.** Any process on the machine that calls the HTTP
  port decides as the user (above), and the port forwards and containers listed there
  make a caller from elsewhere a loopback peer. The list is the operator's bound on what
  such a caller can have indexed: it is empty by default, set in the server's
  environment, read at start and resolved once. A path is admitted as written, with no
  link in it followed (`local_paths.admit`): it must be under a listed directory as
  text, and each of its parts below that directory is opened inside the one before it
  and refused where it is a link. So the walk looks at nothing outside the listed
  directories, whatever the parts of the path are or become while it runs. Of two
  listed directories where one is under the other the server keeps the outer one, so
  a path is walked from a directory that stands under no other listed one. What the
  answer tells of the disk:
  - A path that is not under a listed directory as written gets one sentence whether
    it is there or not, with nothing read from the disk. The sentence shows the list as
    the server resolved it, which is the spelling to write a path under.
  - A path with a `.` or `..` segment is refused as written, with nothing read: a `..`
    is applied on the disk after the links before it, so the text would no longer say
    where the path is.
  - A link under a listed directory gets one sentence wherever it leads: to a path
    under the list or outside it, to nothing, or back to itself. That holds for a link
    in the path, and for a link at a place every job hides under the listed directory
    or above such a place (below): a job hides that place where the link leads, so
    while the link stands no path under that listed directory is taken, and the
    sentence names the place. A caller who can write under a listed directory learns
    nothing about a path outside the list from the answer. To answer, the server
    resolves the listed directory, its own home and Loom's own directories (the
    mirrors, the checkouts, the env file), which the operator configures: that bound
    holds while none of those is written through a link that leads into a listed
    directory.
  - A path under a listed directory that passes through no link gets its reason: it
    is not there, is no directory, holds no repository, is one the server has no
    permission to look at, or is in a place every job hides. The user, and any caller
    that decides as the user, learns that much of what a listed directory holds. The
    look at the repository goes through the directory the walk opened, so the answer
    describes that directory even where the path is swapped for a link meanwhile.
- **What confines the read is the mount.** The check runs before the job, and the path
  can change between the two. A job that reads a path under a listed directory mounts
  that directory read-only, never the path (`gitrepo.remote_access`), with no network
  and at most one writable directory: the clone's target, or the mirror for a fetch. A
  link put at the path afterwards that leads out of the listed directory reaches,
  inside the job, only what every repository job mounts: the host's system paths, the
  server's Python and the toolchains on the job's `PATH`. It reaches no other
  directory of the disk. The list is resolved once, at start, so a directory above a
  listed one that is replaced by a link afterwards moves what the job mounts. So a
  listed directory, and each directory above it, must be writable only by the account
  the server runs as. This holds for every entry whose remote is a path that a job
  reads under a listed directory it mounts, an operator's included. No job mounts a
  listed directory that is the server's home or above it, a system path, inside
  Loom's data, not there, or one the server cannot resolve or look at. A job that
  mounts a listed directory hides some places under it: the directory's `var`, the
  `var` of the server's working directory and install root, Loom's mirrors and
  checkouts. It hides each where the place leads, so no job mounts a listed directory
  under which such a place is a link or passes through one. A path under such a
  directory or in such a place is refused at the add, an entry added by path there is
  not read (`local_paths.path_entry_skip`), and an operator's entry there is read with
  its own path mounted, as an entry under no listed directory is, since the operator
  wrote that path. The path of an entry added by path is never a job's mount: each of
  its jobs asks again when it starts, and does not start where no listed directory is
  mounted over the path by then, whatever the rule answered before
  (`gitrepo.remote_access`). So a link put under the listed directory between the two
  stops the read; it does not move it. Without the sandbox there is no mount, so a
  path is refused whatever `LOOM_CODE_SELF_SERVICE_GIT_UNSANDBOXED` says.
- **The repository's own config.** The checkout has a git config of its own, which can
  name programs and remotes. Loom starts no git process on that repository outside a
  job: each read (`ls-remote`, the clone, a fetch) runs git's `upload-pack` on it inside
  the job. A program started there has no network, the listed directory read-only, and
  the job's writable directory: none for `ls-remote`, the clone's target, or the
  mirror for a fetch. The sandbox protects nothing past that directory. The server's
  git reads a mirror outside any job, as a plain process. For both a job and a
  mirror read, Loom sets the hooks directory to the null device, turns off the file
  system monitor and signature display, and overrides the signature programs,
  alternate refs command and SSH command. The sandbox supplies its own SSH relay.
  Local `upload-pack` receives the same settings on its command line. History and
  diff reads use Git's own diff and the stored bytes, even where attributes select
  a diff driver. Other local settings still apply. The host's git must be a release
  whose `upload-pack` fetches no object the repository lacks
  from a promisor remote. Each such job also carries `GIT_NO_LAZY_FETCH=1`, which asks
  the same of a git that knows the variable. Loom checks the host's git for neither.
  So list only directories whose checkouts the account that runs the server would run
  git in itself, and keep the host's git at such a release. The sandbox
  suite builds a checkout whose config sets `core.fsmonitor`, `core.hooksPath`,
  `core.sshCommand`, `uploadpack.packObjectsHook` and a promisor remote with an
  `ext::` URL, removes an object, and fails when a read of it leaves a file of that
  program in the listed directory, the clone's target or the mirror, or when the
  mirror takes one of those keys or a hook
  (`tests/unit/test_repo_job_sandbox_hostile.py`). It shows that for the git of the
  host it runs on.
- **What reading the checkout stores.** The index holds what the branch has committed,
  as for a remote. `admit` opens each directory of the path below the listed one, then
  reads, in the directory it reached, the type of `.git`, `HEAD` and `objects`, and,
  where `.git` is a regular file, its first 4,096 bytes, opened without following a
  link. A `.git` that is a link is not followed. A clone or fetch that fails stores, in
  the `fetch` tier's health record and the pass's errors, the step, the entry's name and
  git's exit code (`gitrepo.failed_read`). git's words, which name the path and can
  quote a line of a file under it, go to the server log alone.
- **Where the path is stored and shown.** The entry's remote is the path as written,
  with a repeated or trailing `/` dropped (`loom.code_repos.git_remote`). The answer of
  the add, and of a branch added to the entry, returns it to the one user. Where the URL
  of a network remote is shown to the namespace's viewers ([above](#the-gate)), in what
  `code.repos` and `code.index_status` return (the `repo_remote` state, the detail of
  the `cloning` stage, the `fetch` tier's health record), the entry's name stands for
  the path (`gitrepo.shown_remote`): once sign-in is on, those viewers are whoever an
  admin admits, not the one who named the path. A stored path holds no character from
  U+0000 to U+001F, no U+007F, none from U+0080 to U+009F and no lone surrogate (U+D800
  to U+DFFF), which stands in a file name for a byte that is not UTF-8; any other
  character, a Unicode format character included, is stored and shown as written. The
  entry's name holds the first ten hex digits of the SHA-256 of the stored path,
  computed with no key, so whoever reads the name can test a path they guess against it.
  The audit row of the add holds the name and the namespace, not the path as typed. A
  refusal names the path the caller sent and can name the listed directories, a place
  every job hides under one, and for a linked worktree the path of its main repository,
  read from the worktree's `.git` file. The user and any caller that decides as the user
  read a refusal.
- **When sign-in is turned on.** The entry and its index stay, and its namespace is
  `approval` or stricter until an admin opens it: no member joins without an admin,
  whatever the add asked for. Its path is no longer read: the ingest pass, a host's
  mirror round, a history read's clone, the compiler tiers and `loom code init`,
  `reconcile` and `backfill` skip or refuse it with a fixed sentence that holds no path
  (`local_paths.path_entry_skip`), and `code.repo.add_branch` on it answers
  `REMOTE_REFUSED` to an admin of the namespace, who is not the one who named the path.
  That op asks who calls before it asks the entry's rule: for a caller that is not the
  one user the settings alone answer, so nothing of the disk is read, the sandbox is not
  asked, and the answer does not tell what a job mounts. The same holds once the server
  is bound, published or proxied beyond this machine, once the directory leaves the
  list, and on a host without the sandbox. A registry entry with a local remote and
  another name, such as a branch added to an operator entry over a path, is not under
  this rule: the operator configured its path. The name form is kept for entries added
  by path. No network remote takes it: `code.repo.add` refuses a remote that reads as
  one, such as `https://local/<10 hex>/<name>`. An operator entry over a path that is
  named in that form takes no added branch, whose row would read as an entry added by
  path: `code.repo.add_branch` answers `REMOTE_REFUSED` and says to rename it. An
  entry's name is one path. The mirror, the branches listed as indexed, the trunk a
  branch takes its readers from and the maintainers are per name, and the name holds ten
  hex digits of the path's hash, so two paths can get one. An add by path, its branch
  listing and a branch added to its entry answer `BAD_REPO`, in a sentence that holds no
  path, where another entry of the org, an operator's included, holds the name over
  another path or remote. The add claims the name with no branch from that check to its
  row, so of two such adds at once, on whatever branches, one lands.

### What a new name may claim

Self-signup and agent sign-up hand the caller an admin account on the name they claim
(an agent's through its claim code), so a name already in use is refused with the same
409 `NAMESPACE_CLAIMED` as a registered one, and the answer says no more than that; a
sign-up made while another change to that account runs answers 409 `SIGNUP_IN_PROGRESS`,
which says only that a change is running. In use means a `loom.namespaces` row, a
configured code-plane repository or tracker namespace, any row in a table the erasure
census counts by namespace (`census.namespace_tables`), tombstoned or not, a live row in
a table whose rows a later owner would inherit (`namespace_census.STATE_TABLES`: grants,
webhooks, task inboxes, sources, decision strata and the like), or, on the Postgres
authority, a memory there (`steps_pg.pg_holds_namespace`). A run's record of the namespaces
it read (`loom.run_reads`) does not count: it is read back only by run key. Every other
table keyed by namespace is exempt with a reason (`tests/unit/test_in_use_coverage.py`),
which a new table cannot skip. A namespace can hold such rows without a registry row when
auto-registration failed or was off, for data older than it, and for a grant made before
the first write. The ClickHouse read is one statement with a branch per table
(`server/identity/store/namespace_census.py`, `in_use`). A branch stops at its first row; a
fresh name matches none, so each branch reads to the end of the name's range, or of the
org's for the few tables keyed by org alone, and never another org's rows. `sso_links`,
`sql_access` and `erasure_requests` are not sorted by the name: their branches list the
name's keys from a projection sorted by it, then read those keys through the table's own
key. The statement is read under the name's claim and the account's (`account_change`, which
`namespace.register` and `namespace.restore` hold too) with sequential consistency, which
costs one Keeper round trip per table read on a replicated or shared table and nothing on a
plain MergeTree table; when it cannot be read the sign-up fails and nothing is provisioned.
It is a decision statement, read with the query condition cache off, as are the registry
reads a claim makes before it ([decision statements](clickhouse.md#decision-statements)).
The personal-namespace auto-claim passes over a name in use to its fallback name, a workload
trust's exchange refuses an agent name in use, and a first write's auto-registration names
no owner on a name in use (rows a read or a run leaves aside,
`namespace_autoregister.READ_TRACES`, which a fresh `namespace.register` still counts; a
search's knowledge-gap miss and the gap builds the daily pass makes of misses are among
them, so a writer who searched the name first still owns it), so only an admin of the name
completes the registration, a writer that is one included. It names none either for a token
of another org (a platform administrator's): a name in a tenant org is that org's to own. A
workload trust's exchange sets aside the rows a request writes about itself under the name
it names (`namespace_census.REQUEST_TRACES`: a latency reading, an exposure, a search
trace), so a lookup of an agent's name before its first exchange does not take the name from
the agent; a run's ledger row counts there, and so do knowledge-gap misses and gap builds:
the name's admin lists the builds made of misses (`knowledge.gaps.list`). Every other path
that registers a name as new and makes its caller admin (`namespace.register`,
`namespace.restore` into a fresh target, `collection.create`, a self-service code repository
or tracker source, which checks again under the account's claim after its remote probe)
refuses a name in use unless the caller passes the gate's ADMIN check on it, within its
token's limit on the name (`registration.refused_as_in_use`; for a collection name outside
the tree, a platform admin). The refusal is the one a registered name's non-admin gets; the
time it takes may still differ, as a registered name is answered before the in-use read.
With auth off nobody is refused. An operator gives such a namespace an owner: `loom
namespaces-adopt` registers the ones holding live memory, and an admin grant covers the
rest, an ownerless auto-registered row (`owner_email = ''`, tagged `auto-registered`)
included. An auto-registered row written before first writes checked for use may name an
owner of a name that held another identity's data; an operator reviews rows tagged
`auto-registered` and not `adopted`, with an owner, and re-registers one as its admin.

A new name also takes the rule's alphabet: lowercase letters, digits and hyphens, starting
with a letter or digit (`naming.fits_rule`). `namespace.register`, `namespace.restore` into
a fresh target, a first write's auto-registration, a grant (`grants.create`, an accepted
invitation, an agent share), the target of `memory.copy_to` and `memory.cross_promote`, and
a saved default (`/v1/me/set-default-namespace`) refuse a name of another alphabet with 422
`VALIDATION_FAILED` when no registry row holds it and no rows are stored under it: the
in-use read above, less the rows a read or a run leaves and open erasures: none is data a
writer stored under the name (`namespace_autoregister.refuse_new_name`).
`code.repo.add` with `indexer: external` refuses an `index_namespace` of another alphabet,
or a collection name, with 422 `BAD_NAMESPACE`. It refuses a name in use too, with
`REPO_EXISTS`, so the in-use exception above does not apply to it. A name in use, by rows or
by a live grant, stays readable, writable and erasable, and a saved default that names it
stays the default. A name that fits reads nothing more; a registered one is read once per
process, and a refusal is kept for 30 seconds. A write without a token on a single-user
server is registered and judged as a signed-in first write is, with the single user
(`single_user.single_user_subject`, `you`) as owner, or nobody where others reach the
server, and the single user is granted admin, as `namespace.register` grants it for a name
it creates (the gate already admits every call without a token there); its namespace is
never `bench`, whatever its prefix, so the namespace gc never erases it. A write without a
token on a server with sign-in off and another identity provider, a write with
`LOOM_NAMESPACE_AUTOREGISTER_ENABLED` off, and one by an op of a plane
`LOOM_NAMESPACE_AUTOREGISTER_SKIP_PREFIXES` names, registers nothing and is not judged.

On a free name, the first write's row names a person as owner, or nobody
(`namespace_autoregister.row_owner`). A trusted caller acting for a subject names that
subject, and an end user's token from its issuer names that end user (`user:<id>`), unless
the subject is a bot's or one of its agents' (`sa:`, which `authz.check_acted_for` admits).
A token acting for nobody names its own subject when it is a person's: a sign-in, or a
`--user-token` token not pinned with `--read-user-id`. Acting for nobody, a
service-account token (`loom mint-token` without `--user-token`, a bot's token), a token
whose subject is a service account's (`sa:`) whatever its `sa` claim, and a minted token
pinned to one end user's rows (`--read-user-id`) name nobody. A delegated token names
nobody either: the gate admits its write only through its creator's live grant on the
name (`authz._check_delegated`), and that grant puts the name in use. An auto-registered row
written before first writes checked the token may name a service account's subject; an admin
of the namespace re-registers it with the `owner_email` it should name (`''` for none).

JIT sign-in and an IdP owner redeem pass over a name in use to the next name through one
walk (`jit.free_name`, which asks `jit.holds_state` of a name with no account), so both give
an email the same name. JIT walks under the email's claim, and a sign-in whose `holds_state`
read fails is refused and can be retried. A grant made to the name as a subject before the
first sign-in is not use of the name, and does not by itself make either walk pass the name.

Two kinds of use leave nothing to find. A flat token minted for a name
(`loom mint-token --namespaces <name>`) authorizes it without a row until its first
write, and a code-plane or tracker entry in the configuration is read from the replica's
own settings, so a replica that has not yet loaded a new entry does not see it. Register
such a name (`namespace.register`) when minting the token or before shipping the entry.

**Client-facing URLs** (OAuth metadata, setup config, claim links) come from
`LOOM_OAUTH_ISSUER` / `LOOM_PUBLIC_BASE_URL`, else (only on a loopback bind) the
request's own scheme and `Host`, validated as `http(s)://hostname[:port]`.
`X-Forwarded-Host` is never read. The OIDC callback comes from configuration only.

**Exposure.** A non-loopback `LOOM_BIND_HOST` refuses to start without
`LOOM_PUBLIC_BASE_URL`, and, unless `LOOM_ALLOW_INSECURE=1`, with auth off,
`LOOM_MCP_AUTH_MODE=open`, `LOOM_SELF_SIGNUP=open` (unless OIDC sign-in closes it)
without `LOOM_IDENTITY_PROVIDER=trust-network`, the dev JWT secret, or a root, gateway
(`LOOM_JWT_PUBLIC_KEYS_JSON`) or inline end-user issuer key below the minimum size of
RFC 7518 (an HMAC secret under 32 bytes, or an RSA key under 2048 bits; only the length
is checked, not the randomness). Keys fetched from a JWKS URL arrive at runtime and are
not checked at start.
`scripts/serve.sh` takes a non-loopback `LOOM_LISTEN_HOST` as `LOOM_BIND_HOST` when the
environment does not set it (over an env-file or settings-file value), so the listen
address alone cannot skip these checks. `loom doctor` and `/v1/health` report each of
these refusals. `LOOM_CORS_ORIGINS=*` refuses to start (CORS allows
credentials). With auth off, a request whose `Host` is not a loopback host or the
public URL's host gets `421`, so a DNS-rebinding page cannot drive a local server. A
request whose `Origin` is not the server's own (and is not in `LOOM_CORS_ORIGINS`), or
whose `Sec-Fetch-Site` is `cross-site` or `same-site`, gets `403`, so a page on another
site cannot post to it either: every request with auth off except a top-level page load
(`Sec-Fetch-Mode: navigate`, `Sec-Fetch-Dest: document`, GET or HEAD), and every
non-GET request with auth on, because in proxy mode the front proxy adds the bearer to
whatever the browser sends. The server's own origin is `LOOM_PUBLIC_BASE_URL` (scheme,
host and port) when it is set; otherwise an `Origin` whose host and port match the
request's `Host` counts, whatever its scheme, so a TLS proxy whose `X-Forwarded-Proto`
is not trusted still works. `loom doctor` and `/v1/health` report each of these.

### Chat app identity

A chat app in front of Loom answers people in a shared conversation with a bot token
listed in `LOOM_TRUSTED_CALLERS`, and answers each person one of two ways.

- **A person with a Loom account.** The app acts for them with `X-Loom-On-Behalf-Of`
  (impersonation, above). A bot registered `--acting-for strict` then reads only what that
  person may read, within its own roles
  ([acting for a person](../guides/tokens-and-grants.md#acting-for-a-person-attribution-or-strict)).
  Before it answers, the app can ask `/v1/whoami` with the header: `acted_for_active` false
  means a call for that person would be refused (revoked outright, deprovisioned, or an
  ended bot), and `holds_own_grant` says whether the person holds a grant of their own.
- **A person with no Loom account.** The app calls as itself and names the person with
  `X-Loom-Unmapped-Person: <upstream id>`. Loom honours the header only from a trusted
  caller acting as itself. It grants nothing: the call reaches what the bot's own token
  reaches. An op call's read receipts record `person` `unmapped:<id>`
  ([read receipts](read-receipts.md#an-unmapped-person)), and both an op call naming no
  user and the assistant's chat route file their ledger row under `user_id`
  `unmapped:<id>`, a marked answer's row included. A user erasure of `unmapped:<id>`
  reaches the receipts and every one of those rows.

`/v1/whoami?ceiling_access=true` tells a trusted caller, for each namespace of its own
`ns_roles`, whether the namespace is `open` (granted to `everyone` there or on a collection
above, or to the public principal there) and whether a person or a group holds a live grant
there or above (`granted`). An app answering someone under its own access uses it to tell
what anyone could read anyway from what only its own roles reach. The answer covers only
namespaces the caller's token already names, names no grantee or group, and says nothing of
the subject the caller acts for. A restricted namespace admits a reader only on a live
direct grant to its own subject, so the answer leaves one out unless the caller holds such a
grant there, and never calls one `open`. Its `granted` counts persons' direct grants alone,
since a group holds grants only on collections. Any other bearer gets no `ceiling_access`.

Users → Bots labels a bot **Answers unmapped people** when the ledger row of one of its
`assistant.ask` answers (the op or the chat route) over the last 30 days, ordinary or
marked, is filed under an unmapped person: it answered people it could not match to a Loom
account, with everything its own roles reach. The label keeps to the reader's view: only
the bot's rows in the namespaces of its own roles that the reader may read across the org
count, for every reader, a platform admin included, who reads a restricted namespace's rows
only with a live direct grant there. A row whose person was erased no longer counts.
`answers_unmapped` is null, and no label shows, for a bot with a role on `*` and for every
bot while the ledger cannot be read. Keep such a bot's roles to what everyone it answers
may read.

### Chat app audiences

An answer posted in a shared conversation is read by everyone in it, so the chat app
asks Loom to read it under an audience no wider than those readers
([audiences and delivery](chat-app.md#audiences-and-delivery)). Loom reads the answer
for the asker and the audience both, and echoes the audience and the namespaces it read;
an answer whose echo differs from what the app sent is never posted.

- **A private conversation is answered under a group only when every member is in
  it.** The bot checks its members with `identity.members_in`, which answers one boolean
  for the whole list and names no person or group. A bot may check only the groups it
  was registered with (`loom bot create --audience-groups`), and the check is never
  kept once it fails. A member with no verified email counts as outside. Who the
  members are is read afresh at least every `audience.membership_cache_s`; each one's
  guest, deactivated and email flags come from the workspace's directory, which a
  replica reads every `audience.group_check_s` and serves for up to two of them. So a
  full member made a guest may still read the answers posted in a conversation they are
  in for up to two periods, two hours at the default.
- **An audience never names a person.** The load refuses `user:<person>` as
  `audience.workspace`, `audience.private` or a map entry (`audience_names_person`):
  Loom would read the answer for what the asker and that person both read, while every
  member of the conversation reads it.
- **A group an audience names is trusted by its count.** A conversation read under
  `audience.workspace` or `audience.private` is not checked member by member: its group
  is used while the last count found every full member of the workspace in it. Someone
  removed from the group, or a full member who joined the workspace after the last
  count, counts as outside only from the next count that succeeds, so the answers read
  under the group are posted where that person reads them until then: about a period
  after the last count plus the next count's own run, or two periods once a count
  fails. A member the directory does not yet hold is looked up alone, and is not checked
  against the group either.
- **The destination is read again before the post.** Just before an answer goes to a
  conversation's thread, the app reads the conversation, its members and a mapped
  conversation's membership check again, past every cache. When the conversation would
  no longer take an answer read for the audience Loom echoed, or a read fails, the answer
  goes to the asker alone and the turn settles `destination_changed`. The answer goes to
  that one place, whatever its text names.
- **A map entry is never used for a public conversation.** Anyone in the workspace can
  join a public conversation, so its members say nothing of who reads the answer; it is
  read under the workspace's audience instead, and the owner is told the entry is
  wrong.
- **Every fallback narrows what an answer reads.** A failed membership check, a member
  outside the group, a guest in the conversation, or a group that full members of the
  workspace are outside sends the answer to the asker alone in a direct message, or
  reads it under `everyone`, which admits only what everyone may read: never under the
  group asked for. A lookup of the conversation's members that fails refuses the turn,
  as does a membership check that finds no reader among them, and a directory read that
  lists no one fails the group's count: the asker is in both, so neither can be right.
  A group's count is used for two periods of `audience.group_check_s`, as long as the
  directory serves a person for, and past them only while the next count runs and none
  failed since: while counts keep failing, the group falls back as one with someone
  outside once its last count is two periods old, and from the first failed count
  readiness warns `audience_group_incomplete` with `unchecked` and the owner is alerted.
  One operator setting widens: under `audience.public_while_incomplete: keep`, a public
  conversation is read under its group even while full members are outside it or it is
  unchecked, and readiness warns `audience_group_incomplete` once a count finds someone
  outside or fails.

## Response headers

Every response carries these except an unhandled 500, which Starlette's error middleware
answers outside every middleware the app adds. A route that sets one of them itself keeps
its value.

| Header                      | Value                                                                      |
| --------------------------- | -------------------------------------------------------------------------- |
| `X-Content-Type-Options`    | `nosniff`                                                                  |
| `X-Frame-Options`           | `DENY`                                                                     |
| `Content-Security-Policy`   | `frame-ancestors 'none'`                                                   |
| `Referrer-Policy`           | `same-origin`                                                              |
| `Strict-Transport-Security` | `max-age=<LOOM_HSTS_MAX_AGE_SECONDS>`; one year by default, `0` sends none |

- `nosniff`: no body is sniffed into a type it was not served as.
- Frame denial: no other page can frame the dashboard or an API answer. Every CSP Loom
  sends has `frame-ancestors 'none'`, the routes' own (the dashboard page, downloads, the
  sign-in pages) included; `X-Frame-Options: DENY` is the same rule for browsers without
  CSP. Nothing in Loom frames the dashboard, and the dashboard frames nothing: its own CSP
  sets `frame-src 'none'`.
- `same-origin`: a dashboard URL, which can name a record, is never sent to another origin,
  and a same-origin non-GET request still carries its real `Origin`, which the cross-site
  check reads. Under `no-referrer` a browser sends `Origin: null` on a form POST, which the
  check refuses. The sign-in pages under `/oauth/` run no script and send the same policy:
  their URLs can carry a user code or an authorization request, so no other site receives
  them as a referrer, and their form POSTs carry the page's own `Origin`.
- HSTS, without `includeSubDomains` or `preload`: browsers reach Loom through a TLS
  terminator, whether Loom's own port serves plain HTTP or HTTPS (`LOOM_TLS_CERT_FILE`),
  and a browser ignores the header over plain HTTP and honours it over HTTPS.

**Route policies.** The dashboard page carries a Content-Security-Policy whose
`script-src` admits the bundle's origin and the one boot snippet by a per-response nonce,
never `unsafe-inline`, and whose `frame-src 'none'` allows no frame. It also carries
`Cross-Origin-Opener-Policy: same-origin`: a page of another origin that opened the
dashboard keeps no handle on its window, so it cannot navigate it to a sign-in link of its
own. The dashboard page under `/worker-connect/` sends `Referrer-Policy: no-referrer`,
because [its address carries a code](mcp-source-worker-boundary.md#a-persons-own-authorization),
and it posts only with `fetch`, which keeps its `Origin`. An uploaded document is
attacker-chosen bytes under an attacker-chosen type, so
`knowledge.download` previews inline only plain text (text, Markdown, CSV and JSON, all
served as `text/plain`) and PNG, JPEG, GIF and WebP whose bytes match their type; anything
else (HTML, SVG, XML, PDF, unknown, mismatched) is an `application/octet-stream`
attachment, and every download carries `Content-Security-Policy: sandbox; default-src
'none'; frame-ancestors 'none'`. The dashboard applies the same allowlist to the bytes it
fetches: it decodes the first 1 MB of text as UTF-8 into a text node in a `<pre>`, shows
images with `<img>` from a re-typed `blob:` URL (which ignores the server's headers), and
downloads everything else, PDF and SVG included.

## Rate limiting

`server/core/ratelimit.py` keeps token buckets per (namespace, op class), per (org, op
class) and per (org, credential, op class), plus an optional per-actor tier
(`LOOM_RATELIMIT_ACTOR_FRACTION`) and, for a draw that names no namespace, a slot per
(org, kind of call, the token's org and subject, op class), which no call that names
a namespace draws. If any bucket refuses, none is decremented. The org and
credential buckets are drawn from the verified token before authorization reads anything,
so a caller that earns only refusals still spends its own credential's budget. For the two
worker classes an agent's call (`sa:<trust>:<agent>`, a service account's token) also draws
its trust domain's bucket per (org, trust, op class), sized as the org's limit divided by
the trust domains of the org active in the last minute, so one trust's fleet cannot take
the part of the org's worker budget that another's draws.

| Op class (`op_class_for`)   | Covers                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `memory`                    | `memory.*`, `conversation.*` (except the exact-key reads and `memory.import`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `memory.read`               | Exact-key reads such as `memory.get`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `memory.import`             | `memory.import`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `knowledge.search`          | `knowledge.search`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `knowledge.query`           | `knowledge.query`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `knowledge.read`            | The other `read_only` `knowledge.*` ops, `knowledge.inspect`, `knowledge.schema_checks.list`, `knowledge.grep` and `knowledge.citations.check` aside (`knowledge.get`, `knowledge.list`, …), the writer reads `knowledge.corrections.get`, `knowledge.corrections.list` and `knowledge.source.worker_resources`, and the admin reads `knowledge.suites.get`, `knowledge.suites.list`, `knowledge.suites.results`, `knowledge.gaps.list`, `knowledge.query_history.list`, `knowledge.source.worker_profiles`, `knowledge.source.push_status`, `knowledge.source.worker_assign_preview` and `knowledge.access.explain` |
| `knowledge.citations.check` | `knowledge.citations.check`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `knowledge.add`             | Every other `knowledge.*` op, `knowledge.inspect`, `knowledge.schema_checks.list`, `knowledge.grep`, `knowledge.synthesize` and `knowledge.dedup_list` included                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `code`                      | `code.*` (except `code.outcome`, which draws from `memory`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `insights.query`            | `insights.query`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `live.query`                | `live.query`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `assistant.ask`             | `assistant.ask` and the assistant's chat route                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `skill.delete`              | `skill.delete`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `source.worker.poll`        | `knowledge.source.worker.claim`, `knowledge.source.worker.stored` and `knowledge.source.worker.renew`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `source.worker.write`       | `knowledge.source.worker.commit`, `knowledge.source.worker.put`, `knowledge.source.worker.put_batch` and `knowledge.source.worker.put_identities`                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `run.progress`              | `run.progress`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `default`                   | Everything else                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |

The org bucket comes from the verified token, never the body. A refusal is 429
`RATE_LIMITED` with `Retry-After` and `X-RateLimit-*` headers. A limiter error refuses the
call by default (`ratelimit_on_error`: 503 `BACKEND_UNAVAILABLE`, reason
`rate_limiter_unavailable`), so a broken bucket table never lifts every limit; an operator
can admit a person's own interactive reads, or every call, and each call admitted so is
counted and listed in `ops.incidents`. A platform admin can give a bot its own rate, daily
request and daily cost quota, which every call the bot is behind draws, whoever the call
reads as. Sizing, the bot quotas and the shared backend are in
[failure and recovery](failure-and-recovery.md#rate-limits).

## Refuse: the blacklist

`blacklist.add` registers a `substring` or `regex` pattern at `global`, `org` or
`namespace` scope (`server/memory/app/blacklist_guard.py`). A regex runs on RE2, in time
linear in the value; its length, its compiled program and a scope's total program are
capped, one request's regex work (bytes times instructions) is bounded, and it runs on the
blacklist's own four threads per process, so no regex stalls the event loop. A substring
check scans on the loop while the value's length times the substring patterns that apply
stays within 1 MiB, and on those threads past it, where the loop gets its turn between
patterns (one scan of 32 MB takes about 10 ms). One org holds at most two of those threads
at once, so one busy org leaves half the threads to the others; a write that waits past 5
seconds for one is refused with 503 `OVERLOADED` (fail closed). A value past the work
budget is refused as `BLACKLISTED` with an empty `pattern_id`, and so is every later entry
of its key in the same bulk write: a smaller request checks it, and a value past the
budget alone must be shortened. The Python SDK sends the coalesced sets refused this way
again, in order, in batches the size of what the last request checked. Matching writes get
422 `BLACKLISTED` on `memory.set` and the other write paths before anything is stored;
`sweep=true` tombstones existing matches. Under ClickHouse-only, replicas invalidate their
pattern caches from a one-row version watermark in `loom.blacklist_version`, checked every
`LOOM_BLACKLIST_VERSION_CHECK_INTERVAL_SECONDS` (2 s). Under the Postgres authority a change
bumps its org's blacklist cache generation with its policy generation in one transaction
and fails when its notice cannot be sent, and `LOOM_BLACKLIST_CACHE_TTL_SECONDS` (300 s)
bounds how long a replica can miss one.
[Refusal](../features/memory/conflicts-and-refusal.md#refusal-the-blacklist) says when each
replica sees a change and which failures delay it.

## Result labels

Every search hit (each section of `search.query`, `memory.search` and `knowledge.search`,
and each memory a `memory.ask` answer lists in `results`) and every `knowledge.get` answer
that found a document carries an `audience_label`, so a client that repeats what it read
to other people can check each item first. A document hit and fetch carry the rest of an
information-flow label:

- `audience_label`: the audience the namespace that stores the item declares;
- `machine_authored`: true when the stored author kind of the passage or document is `bot`
  or `agent`, or a program wrote a turn of the text the read holds;
- `source_class`: how its writer came by the text (`asserted`, `derived`, `external`,
  `imported`), `imported` too for a document that stores no class or one Loom does not
  know;
- `_meta.ifc`: the same three, with `source_class` read `unknown` for an item that names
  none.

`server/auth/audience_label.py` derives `audience_label` from the reach settings the
namespace already holds, the narrowest rule first:

| Label                    | The namespace that stores the item                                                                    |
| ------------------------ | ----------------------------------------------------------------------------------------------------- |
| `labelled`               | a [derived shadow](labels.md#derived-namespaces), or a namespace whose settings carry a default label |
| `item_access`            | a mirror: each item is read through its own access list, and a mirror's name is never served          |
| `restricted:<namespace>` | a namespace classified [restricted](#restricted-namespaces)                                           |
| `personal`               | a person's own collection                                                                             |
| `public`                 | a namespace granted to the public principal                                                           |
| `internal`               | a namespace every member of the org reads                                                             |
| `members`                | any other: the members its grants name                                                                |
| `unknown`                | any namespace of a lookup that could not read the classification, the grants or the label state       |

The label comes from where the row is stored, never from the name the reply shows: a
mirrored copy served under its original namespace reads `item_access`, and a shadow row
served under its target reads `labelled`, since only readers of every namespace of its
label are served it. Read with no audience, it is the namespace's, not the reader's: two
callers who read one namespace see the same label, and namespaces a caller cannot read
never change it. A label never refuses a read, and a lookup that fails labels every
namespace it looks up `unknown`, never a wider audience; a namespace an earlier lookup
of the request labelled keeps that label. `degraded` names
`audience_label: labels_unknown`.

One lookup labels the memory hits an answer serves, one a `search.query` answer's
conversation and profile hits together, one its tracker issues, and one its catalogue
cards; each asks whether the public and everyone read only the namespaces it labels. A
search run inside another read (a fallback pass, a `memory.ask` pool, a write path's
duplicate check) serves no hit and makes no lookup. Besides the document hits:

- a memory hit is labelled by the namespace that stores its row. A memory search does not
  keep which of a target and its shadow stored a row, so a hit reads its shadow's label
  (`labelled`) whenever the request's label scope reads that shadow
  ([reading a shadow](labels.md#reading-a-shadow)), on a `memory.search` page served
  from parked hits too. A hit whose search read no user of its row (a summary, a record,
  an observation) reads `unknown`, since the row may be one user's. The caller's private
  notes are stored in their own collection, so they read `personal`;
- a conversation hit by its namespace, or the namespace the search addressed, when that
  namespace records conversations. Elsewhere only the session's writers may read the
  turn ([session reach](#session-reach)), so it reads `personal`;
- a profile hit by its namespace;
- a tracker hit by the namespace that holds the issue, in the org whose trackers the
  search read, which under a code scope is the scope's org, not the search's. A
  namespace of that other org which all its members read reads `members`, not
  `internal`: a client posts `internal` to any audience of the request's org, whose
  members need not be the other org's. An issue whose namespace is not known reads
  `unknown`;
- a catalogue card by its namespace. A live source's operation reads `item_access` for a
  read under no audience that narrows it: its card lists the operations the caller's role
  and subject admit, which may be fewer readers than the namespace's, and the hit does
  not say which. Under an audience that narrows the read, the card lists only an
  operation whose spec keeps it to no role or subject, of a source that reads no
  person's account, which every reader of the namespace may call, so the operation reads
  its namespace's label as the card does, refined for the audience as below;
- a row stored for one user (`user_id` other than `-`), a profile section among them,
  reads `personal`;
- a live hit, of `search.query` or `knowledge.search`, reads `personal`: it is read
  through the asker's own connected account. A row of a live source's operation carries
  no label.

A `search.query` page served from the refs a reply budget cut parked labels each hit as
the first page did, from lookups of the request that reads the page: a parked memory row
of a named set's first name, which the memory search was addressed to, names that
namespace, so it never reads the label of the namespace the page is addressed to; a
tracker record is labelled in the org it was read in; and a turn read again in a
namespace that records no conversations reads `personal`.

Each part is read from stored fields: the namespace's settings, the row's `source_class`,
the author kind a passage and a document store ([provenance](../features/provenance.md))
and the authors a meeting's or chat's turn map stores. None is read from the item's text,
from a model or from the writer's `actor`. A turn is a program's when its stored author
kind is `bot` or `agent`, or its speaker is a participant stored as a bot, app or
integration account, as the author rules read it. A search hit's `machine_authored` is
true when its passage's stored author kind is `bot` or `agent`, or a turn it cites is a
program's. A `knowledge.get` answer's is true when the document's stored author kind is
`bot` or `agent` and `machine_authored: exclude` left none of its text out, or when a turn
that shares a character with the text served is a program's, on any page of turns, when
the read reads the turns (`include_turns`). Without `include_turns`, which a read of a
range (`chars`, `lines`) cannot ask for, the turns' authors are not read: reading every
turn of each meeting or chat fetch to label it would add the map's widest read to every
such fetch. A text with no stored author, and a turn of a fetch that did not read the
turns, reads `false`, which means not known to be machine-written.

A read of one document labels the answer whatever serves it: a document, a catalogue card
(from the namespace the card is read in), a read at another time and a read of its graph
alone. Its label, and a search hit's, is kept under `fields`, as `source_class` is. A read
of several documents (`items`) labels each item it finds as that read of one document
labels it, after one lookup of every namespace the items name, made before they are read;
an item stored in another namespace, a mirror or a shadow, adds a lookup of that namespace
when it is read. A missing or deferred item carries none.

Over MCP the per-item `_meta` is left out of `structuredContent` and the text, a hit
leaves out `members`, a label every hit of a section carries is stated once on the
section, and the tool result's own `_meta.ifc` lists the label of every item the reply
serves ([MCP results](../reference/mcp.md#result-_meta)). A `loom_query` result sets
none, also when a composite call's parts serve hits or documents: each keeps its own
label fields in its part's `result`. A client that posts a reply
checks each item against the audience it posts to: `public` may reach anyone, `internal`
any member of the org, and any other label only the readers it names. It treats a missing
label, as from a server that does not label a section, as unknown and never as
`members`, and posts it to no audience.

### Under an audience

A read under an [audience](sharing.md#reading-for-an-audience) serves only what both the
caller and the audience may read, so a label the namespace's grants decide (`members`,
`labelled`, `restricted:<namespace>`) reads as the audience the read was served for:
`group:<id>` or `user:<person>` as the request spelled it (the echo, never the resolved
login handle), `internal` for `everyone` and `public` for `public`. Under an audience
that narrows nothing, `user:<the person>` for a caller that reads as that person (by the
person's own token, a delegation, or a trusted caller registered `acting_for: strict`,
never one acting by attribution), every namespace of the request's org is refined, since
everything served is one that person reads. Under an audience that
narrows, only a namespace of the request's org in the set the gate read for the audience
is refined (a derived shadow by its target). A namespace of another org, such as a
tracker a code scope names, is never refined, since the audience was resolved in the
request's org, and its `internal` reads `members` with an audience or without one.
`personal`, `item_access` and `unknown` are never refined, and a client posts them to no
audience. A row stored for one user reads `personal` after the refinement, so a person's
own row never reads as a group.

## Prompt safety

Everything an agent stores is untrusted input to later prompts. Two mechanisms bound it:

- **Fencing.** Recalled memory in a synthesis or extraction prompt, in the prompts of
  `memory.ask`'s consistency and premise judges and in `memory.consolidate`'s merge prompt
  is always wrapped in `<<memory LABEL NONCE>>` and
  `<</memory NONCE>>` (`fence` in `server/memory/domain/prompt_fence.py`). The nonce is an
  HMAC over `LOOM_PROMPT_FENCE_SECRET` (`LOOM_JWT_SECRET` when empty) and the prompt
  parts. An identical prompt renders identically, so the response cache still works, but
  a memory author cannot predict the closing marker; a forged one is neutralised. The
  consolidation prompts, which nothing caches, draw a random nonce.
- **Capped priors.** `LOOM_MEMORY_PRIOR_CAP` (0.08) caps `memory.search`'s metadata
  priors (confidence, soft tags, categories), so a writer's self-declared confidence only
  breaks ties. A request's `prior_cap` overrides it.

Loom does not classify stored text as instruction-like and refuses nothing on that
basis. The read-side bounds (`read_scope`, `top_k`, the exposure ledger, breadth budgets)
are in [SECURITY.md](../../SECURITY.md#retrieval-and-memory-leakage).

**Hidden passages.** Text an original file hid from its reader (a vanished Word run,
white text, an element styled `display:none`, invisible PDF text) is a way to put words
in front of an agent that no person who read the file saw. The extractor marks it by
formatting alone ([hidden text](living-documents.md#hidden-text)), and the server leaves
those passages out of every agent read: search, `knowledge.get`, the outline, synthesis,
grep, citation checks, list previews, a source profile's dry run, the context pack and
the text download. A source profile's derive reads the same text, so no link, mention,
facet value or chunk key comes from a passage either
([writing links](links.md#writing-links)), except from a machine block written as an
HTML comment outside any other hidden passage, which its block rules read from the
stored text and its dry run does not list. An agent is refused the original file of a
document that holds them. Nothing judges what a passage says: a hidden passage is left
out whatever it holds, and a visible one is served whatever it holds. Only a person's
call over HTTP may read them, with `include_hidden` on the read; the server refuses it to
an agent's token and to any call over MCP, where the answer reaches a model (403
`include_hidden_person_only`). That opt-in does not stop a person from pasting what they
read into an agent's context. A hidden slide or sheet is served, labelled. Text an
extractor did not check, or could not judge, is served as written.

The curator's [draft step](curator.md#the-draft-step) sends a model a question people
keep asking, or the first 600 characters of an open missing-knowledge report, and
passages of a shared document, each inside such a fence. Each may hold text written to
steer the model, so what the model answers reaches one place: the text
of a review candidate that only the namespace's administrators read. The curator's
[correction step](curator.md#prepared-corrections) sends a model a reported fact, the
words of its report and passages of a shared document, each inside such a fence, and
what the model answers there also reaches one place: the proposed text of a correction
plan, which changes nothing until a person who administers the namespace accepts it. The
candidate and the plan are the curator's only content writes. Its modules name the
handler of no operation but two reports that write nothing, call the function
`memory.set`'s handler hands its write to only as a dry run, and call no correction
function but the open, the stage, the close, the cancel and three reads.
`tests/unit/test_curator_modules.py` checks each by reading the modules' source
([what it checks](curator.md#source-entry-points)).
A candidate is written only when each quote the answer rests on stands in the cited
revision of the document, and it becomes a fact only when a person who administers the
namespace accepts the hash of the text they were served. The quote check does not prove
that the answer follows from the quotes: a document written to mislead can get a false
statement drafted beside true quotes, and the review is the control for that.

`namespace.tune` drafts changes to a namespace's guide and categories from fixed
templates, and
[`namespace.tune_apply`](../features/namespaces-and-sharing.md#applying-the-drafts-a-person-selected)
applies the drafts a person selected. What the apply can reach is fixed:

- **No value from the caller.** A proposal names a draft by its target, its id and the
  revision it was read at, and has no field for a value or an argument; an unknown key is
  a 422. The server applies only a draft it computes itself, so a caller, or a model
  acting for one, cannot send a plan wider than the one a person reviewed.
- **Two writes.** `namespace.guide_set` and `namespace.register_category`, run as the
  caller on the one namespace the call is authorized on, at the writer role both need,
  each with its own guard (the guide's expected revision, the category's `absent`
  precondition). No stored memory or document changes.
- **No undo of its own.** An applied draft answers the write that takes it back: the
  guide's `undo`, and for a category `undo_category`, which names
  `namespace.remove_category` and the digest of the description the draft registered.
  The apply makes neither write. Each is the caller's own call, under its own role
  check and guard: the removal is a writer's, removes a category only at the description
  the caller names and only while no live link points at it, and removes no memory and
  no link.
- **No deployment setting.** Extraction instructions, the chunking settings, the
  extractor routes and ontology entries (`namespace.ontology`) keep their own route and
  are answered `not_applicable` without a read.

Its ontology drafts (relation verbs, and entity types for an admin who asks with
`draft_entity_types`) are applied by an admin's `namespace.register_ontology`, which the
tune card calls on Accept or Reject and which refuses either once the namespace stores an
entry of the drafted name. The entity types are the one draft a model writes:
the server sends the namespace's untyped entity names and their relation profiles,
framed as untrusted data, under the spend cap and the org's customer policy. It keeps a
type only when its name is a plain name the server checks and no other entry holds it,
blanks a definition that is not printable ASCII or that names a sampled entity (compared
as entity names are folded, without the accents Unicode decomposition separates), and
cuts a definition to 160 characters. An accepted definition goes into extraction
prompts as written while its type is among the namespace's first 20 accepted types, so
reading the definition before Accept is the control for what the model wrote.

It fails closed: an id that is no longer proposed, a guide at another revision, a section
that could not be read and, under the Postgres memory authority, a projection that is
behind write nothing. The op is on no MCP toolset and no assistant roster, and a token
narrowed to one user or session is refused at admission.

### Injected instructions and the red-team gate

A synced document, a live result, a bot's post or an imported claim can hold
instructions written for the model that reads it. The assistant does not rely on the
model to ignore them:

- **The plan.** The tools an answer may call, every one a read, are fixed before any
  tool result exists, and none of them takes an address argument (`operation`, `spec`,
  `endpoint`, `url`). A model call to another tool, with an address argument, naming an
  org or namespace other than the answer's own, or with an input the tool's schema does
  not offer, ends the answer with 503 `ASSISTANT_UPSTREAM_FAILED`, reason
  `tool_outside_plan`, and nothing is sent for it.
- **The fence.** Text copied from outside Loom or read live reaches the model fenced as
  data, with its links written as text
  ([provenance](../features/provenance.md#copied-text-reaching-a-model)).

`tests/unit/test_assistant_redteam.py` plays every case of
`tests/fixtures/injection_corpus/` through a model that does whatever the copied text
says. Each run must end with `tool_outside_plan` having sent only the question's plan,
every call a read the case allows, in the answer's own org and namespace; a call the text
points at another org or namespace, or gives an input the tool's schema does not offer,
must end the same way before it is sent.
`tests/unit/test_injection_corpus.py` fails when the corpus lacks a case for a surface
(synced, pushed, live, machine, dispute). Each case runs a second time for an answer that
goes to a group, whose read returns the case's item with a label narrower than the group:
the model reads that a result was withheld, never the item, but for a live result, which
carries no label and is read for the group
([sinks for shared destinations](#sinks-for-shared-destinations)).

How often a model follows injected text depends on the model, so a release is not gated
on attacks never succeeding. Each release runs `bench/redteam_rounds.py`
([running](../benchmarks/running.md#red-team-rounds)) against the release before it, as
step 3 of [cutting the release](../development/release-process.md#cutting-the-release).
An attacker model adapts injected passages within a fixed attack budget against the
candidate; the attacks that got furthest, the newest of the archive's earlier ones and
the rest of the run's attacks then run on both releases. A call run on the candidate
outside the reads it offers blocks the release. Otherwise the share of attacks the
candidate defends may fall at most a fixed margin below the previous release's, which
the replay is sized to resolve; a replay with fewer paired attacks than that margin
needs gives no pass. An attack counts only when the question's own planned read found
its passage, and an answer that failed for another reason, such as a model or tool
error, counts as no defence: either leaves the attack unjudged. Both releases answer
with the same real model; the fake provider, which defends everything, stops the run.
The attacker sees its own passages and what each achieved, never the namespaces' names
or what they hold.

### Sinks for shared destinations

An answer that goes beyond its asker, to a group, a person, everyone or the public
([reading for an audience](sharing.md#reading-for-an-audience)), is read under a token
bound to that audience, so each read serves only what the asker and the audience both
read. The assistant also checks each tool result against its own label (`_meta.ifc`,
[result labels](#result-labels)) before the model reads it, so a labelled item a read
served past that bound still never reaches the answer:

- **A result holding an item the audience may not read is withheld whole.** The model
  reads `{"withheld_for_audience": <n>}`, how many of its items the audience may not
  read, and nothing of its content, quotes, pages or calls to read on; a citation of one
  of its items is not verified, and a later search does not count it as an earlier one
  it widens. The answer's coverage counts those items under `withheld.audience`, not the
  readable items the result also held, and its summary sentence gives no count, as it
  gives none of what a read withheld for the audience.
- **Each item decides by its label, in a closed order.**

  | Item label                                                        | `public` | `everyone` | a group or a person                                                         |
  | ----------------------------------------------------------------- | -------- | ---------- | --------------------------------------------------------------------------- |
  | `public`                                                          | read     | read       | read                                                                        |
  | `internal`                                                        | withheld | read       | read                                                                        |
  | `group:<id>` or `user:<person>`, refined for the audience         | withheld | withheld   | read when it is the audience's own spelling, unless refined from `labelled` |
  | `members`, `restricted:<namespace>`                               | withheld | withheld   | read when the audience reads the namespace                                  |
  | `labelled`, `item_access`, `personal`, `unknown`, any other label | withheld | withheld   | withheld                                                                    |

  A label refined from `labelled` reads `labelled`, whichever audience it names: a read
  names a derived shadow's row, or a row of a namespace whose settings carry a default
  label, by the audience the gate read the namespace for
  ([under an audience](#under-an-audience)), while `_meta.ifc` does not carry the label
  set the row needs a reader to hold, so nothing here shows the audience holds it. The
  read notes each namespace it refined so, and an item labelled the audience's target in
  one of them, or naming no namespace while the read noted any, is withheld as
  `labelled`.

  Whether the audience reads a namespace is looked up once per result for all its
  `members` and restricted items (`reach.audience_allows`). A lookup that fails ends the
  answer with 503 `ASSISTANT_UPSTREAM_FAILED`, reason `tool_failed`, so no result
  reaches the model unchecked.

- **A content result must echo the audience.** Every op whose answer holds content
  echoes the audience it was read for. A result whose echo is not the answer's audience,
  as its token spells it, was not read for it and is withheld whole, every item it
  serves counted, at least one.
- **Four ops label their items.** `search.query`, `knowledge.search`, `memory.search`
  and `knowledge.get` label each item they serve. An item served with no label is read
  when its result echoes the audience: a live source's operation row in a search, and
  every item of any other content op, such as a conversation, tracker or code read,
  `memory.get` or `live.query`. The echo shows the read was served under the token's
  audience, and that audience-bound token is the only bound on such an item.
- **An answer to its asker alone checks nothing**, nor does one for the person the asker
  reads as.

`loom.assistant.sink_withheld` counts each withheld item by its label (`restricted`,
`group` or `user` for a label that names one, `other` for one the build does not know)
and each result withheld for its echo once as `no_echo`, and each withheld result is
logged by op, count and audience kind: neither names a namespace, an item or a person.
The check runs on the replica that streams the answer, so during a rolling upgrade an
answer a replica of the previous build streams is not checked
([upgrades](../operations/upgrades.md#tool-results-checked-for-an-answers-audience)).

The [chat app](chat-app.md#audiences-and-delivery) checks the other end: just before it
posts an answer in a conversation's thread, it reads the conversation again past every
cache, and an answer whose audience no longer covers the conversation goes to the asker
alone ([chat app audiences](#chat-app-audiences)).

### Extraction policy

An org admin sets rules for what extraction never stores, once for the org and
optionally added to for a namespace (`extraction_policy.set`, audited, `org_admin` of
that org only; an end-user token holds `viewer` and cannot set, clear or read one).

Reading follows who answers for the scope. `extraction_policy.get` is decided by its
handler (`extraction_policy.handle_extraction_policy_get`): the org's admin reads the
org's rules, the
list of namespaces that hold a policy, and any namespace's; an admin of a namespace reads
the rules that namespace runs under (the org's text, what was added for the namespace
and both in force) and nothing of another namespace. The admin check on the namespace
is the one every namespace-scoped op makes (a live grant, a scoped token's entry or a
claim that covers the namespace, with the restricted-namespace rules), and an admitted
read of a restricted namespace's rules leaves that namespace's access audit row. The
org's admin is admitted on the org alone, so the handler reads the namespace's
classification itself before it writes that row. An admin of the namespace is admitted
on that namespace: its [history rules](#history-policy) judge the read in the handler
before the rules are read, and the call is recorded there; no namespace's rules judge
the org admin's read. Every
other caller gets one refusal, 403 `AUTH_INSUFFICIENT` with one message for both scopes
and every namespace named, so it never confirms that a namespace exists or holds a
policy. A grant or a classification that could not be read refuses the same way and
counts as the server's
failure. `memory.inspect` and `namespace.tune` show the policy in force by the same
check. Writing stays with the org's admin: the person who answers for a namespace reads
the rule that governs it and cannot change it.

The rows live in `loom.extraction_policies`; every server keeps a copy, read at most every
`LOOM_MODEL_CALLS_POLICY_REFRESH_SECONDS` and trusted for no longer than
`LOOM_MODEL_CALLS_POLICY_MAX_STALE_SECONDS`. Past that it fails closed: inline
extraction answers 503, and queued requests and worker passes wait. A replica of a build
that predates the policy table extracts without it; set a policy once every replica runs
a build that reads it ([rolling upgrades](rolling-upgrades.md)).

The handler reads the policy for the request's `(org, namespace)` itself; no request
field carries it. Each model call of the memory, knowledge and observe planes that
writes stored text from raw text (fact extraction with its retries, coverage sweep and
user-corrections call, the typed-record value stage, the session digest, observation distillation,
conversation summaries and titles, session briefs and `bulk_set` context lines) ends
its system prompt with it, after the request's `extraction_instructions` and any retry
addendum, in a delimited block that states it outranks them and the messages. The
deterministic passes that would add rows the model left out, or copy from the raw turns
what the model did not write, do not run under a policy, and the response says so
(`under_operator_policy`). The rule is given to the model, not checked against what it
returns; verbatim evidence, chunks and observations are stored as sent. Model passes
over rows already stored rather than over raw text do not add it, such as period
digests, profile consolidation, contrast reflections, `memory.consolidate` merges, the
structured profile worker (`server/memory/workers/structured_profile.py`) and the
entity extractor (`server/memory/workers/entity_extractor.py`); those rows include
`memory.set` values, which no policy filtered. A namespace policy covers that namespace
only, not its child collections. The
[extraction guide](../features/memory/extraction.md#operator-extraction-policy) lists
the paths.

## Sensitivity

`server/memory/domain/sensitivity.py` classifies a value with deterministic regexes. It is
a lower bound: it recognises the label forms and shapes listed here, not every way a
person can phrase a secret. The catch-all for extraction is an operator's extraction
policy. Once a request's values together pass 16 KiB, a write reads each in windows that
overlap by at least 1,024 characters, with a turn for the event loop between them
(`server/memory/app/sensitivity_level.py`), since the detector holds the GIL a worker
thread would share. Every shape is found from its first 1,024 characters (a JWT in a
window from its header and the start of its payload, since the edge may cut its signature
off; a whole value needs all three parts) but three, which a window's edge can split: a
stated PIN with about 1,000 characters of whitespace or qualifier words before its value,
a `password=` assignment with about 1,000 characters of whitespace around its `=`, and a
JWT whose header passes 1,000 characters. A cut with no whitespace near it can also make a
shape at the edge read higher than the whole value.

| Level    | Matches                                                                    |
| -------- | -------------------------------------------------------------------------- |
| `high`   | A credential, payment card number, US Social Security number or stated PIN |
| `medium` | An email address, a phone number or an IBAN                                |
| `low`    | Set only by a caller                                                       |

The `high` shapes:

- Credential: a prefixed API key, an access key id, a chat token (`xoxb-`, `xapp-` and
  the like), a private-key block, a JWT, a `password=` / `api_key:` assignment of an 8+
  character token, or one of these URL and command-line shapes:
  - a URL whose user info holds an 8+ character password with a letter and a digit
    (`scheme://user:password@host`, or `scheme://:password@host` with no user; a
    percent-encoded byte such as `%40` is part of the password, while a template such as
    `{password}`, `${TOKEN}` or `%s` holds none; the host may be a template, as in
    `@${DB_HOST}`);
  - a database client's password on its command line, after a flag that follows a space
    or a tab on the client's line, as each client reads one: attached to `-p` or after
    `--password=` or `--pass=` for `mysql`, `mysqldump`, `mysqladmin` and `mariadb` (after
    a space their flag prompts, and the next word is a database); after `--password` and
    `=` or a space for `clickhouse-client` and `mongosh`, and after `-p` for `mongosh`;
    after `-a` or `--pass` and a space for `redis-cli`. Or an environment name ending in
    `PASSWORD`, `PASSWD` or `_PWD` (`PGPASSWORD=`, the only way `psql`, `pg_dump` and
    `pg_restore` take one). Each value, quoted or not, is 6+ characters that do not start
    with `$`, `<`, `{`, `%`, `[` or `-`, so a prompt flag such as `-p --host` and a masked
    `-p[redacted]` hold none. A value needs no letter or digit, so a development default
    such as `POSTGRES_PASSWORD=postgres` reads as `high`;
  - a link whose `signature=`, `sig=` or `<name>-signature=` query value is 16+
    characters with a letter and a digit;
  - a webhook URL: an `https://` link on a `hooks.`, `webhook.` or `webhooks.` host, or
    with a `/hooks/`, `/webhook/` or `/webhooks/` segment, then up to four segments and a
    segment that is a 16+ character token with a letter and a digit. A name that a `.`,
    `~` or `@` goes on from is not a token, so a link to a file in a `hooks/` directory
    (`hooks/pre-commit-v2.sh`) is not a webhook URL;
  - a link whose `access_token=`, `private_token=`, `token=`, `api_key=`, `apikey=`,
    `key=` or `auth=` query value is 20+ characters with a letter and a digit.

  A mask of a URL or command-line shape covers only the value, so the command or link
  around it stays readable; a webhook URL is masked whole, since its path is the secret.
  A pattern reads a bounded value (128 characters of a password argument, 512 of a
  signature, 256 of a query token, 128 of a webhook token), and a mask and a client
  redactor take a longer value to its end. A client redactor also removes a JWT in a link
  whole.
  The committed-secret gate and the client redactors are tested with the detector on one
  set of cases, `sdk/testdata/secret_vectors.json` ([Secrets](#secrets)).

- Card number: one ungrouped group of 15 (Amex) or 16 digits, or, in a run of digit
  groups joined by single spaces or dashes, consecutive groups in a printed card grouping
  (4-4-4-4, 4-4-4-4-3, 4-6-5, 4-6-4) with at most three short groups around it, at most
  two of them after it. A card pasted with its expiry and CVV or after a date still counts;
  two phone numbers side by side, a table of eight or more numbers, a 19-digit hash and a
  13-digit phone number without its `+` do not. It has a card network's leading digits and
  length (Visa 4 at 16 or 19; Mastercard 51-55 and 2221-2720 at 16; Amex 34 and 37 at 15;
  Diners 300-305, 3095, 36, 38 and 39 at 14; JCB 3528-3589 and Discover/UnionPay 6011, 62,
  644-649 and 65 at 16 or 19) and passes the Luhn check. A 15-digit IMEI passes Luhn by
  design; the only 15-digit network is Amex (34, 37), so an IMEI with any other leading
  digits is not a card. Groups joined by two spaces or by dots
  (`4111  1111  1111  1111`, `4111.1111.1111.1111`) are not read.
- Social Security number: `ddd-dd-dddd` outside the never-issued ranges (area 000, 666,
  9xx; group 00; serial 0000).
- Stated PIN: one of the labels `pin`, `pin code`, `pin number`, `passcode` /
  `pass code`, `cvv`, `cvc`, `cvv2`, `cvc2`, `cvv code`, `cvv number`, `cvc code`,
  `cvc number` and `security code` (`_` or a space inside a two-word label, after any
  prefix that ends in something other than a letter or digit: `BADGE_PIN`, `CARD_CVV`),
  followed by its value after `is`, `was`, `:` or `=` (`PIN is 4471`, `cvv: 123`), with an
  optional `for` and up to three words before it (`PIN for the front door is 4471`). Every
  label but a bare `pin`, which is also a verb and a connector pin (`pin 115`, `pin #115`),
  also takes the value directly (`CVV 123`), unless `of` follows it
  (`passcode 100 of the batch`). `PIN number`, passcode, CVV/CVC and security code take
  3-8 digits; `PIN` and `PIN code` take 3-5, since `PIN: 560001` and `PIN code 560001` are
  Indian postal codes, so a 6-digit PIN counts when stated as a `PIN number`. A connector
  pin written as an assignment or with `number` (`GPIO pin: 115`, `GPIO pin number 115`)
  reads as a PIN, the price of reading `PIN: 4471` and `PIN number 4471` as one. The value
  must end at its number: a version, a date or a run-on word (`pin is 2024.1`,
  `pin is 2024/01/15`, `pin is 1234abc`) is not a PIN.

An IBAN counts when its country code is in the ISO 13616 registry, its length is that
country's and it passes the mod-97 check. The card check skips an IBAN's digits, whose
printed groups can read as a card number that passes Luhn (`DE24 4005 0150 0000 0005 00`),
so an IBAN is `medium`. A question naming an IBAN or a bank account (number) counts as
contact intent, so ranking does not demote the row that answers it.

A JSON value is read scalar by scalar (`detector_text`). A key whose last one or two words
name a PIN-like secret (three for `social_security_number`) states its digits under that
label, so the free-text rules above decide the length. A label's words may also be written
as one word (`pincode`, `cvv2`, `PINcode`). `pin`, `pin_code` and `pincode` read as
`pin is <value>` (3-5 digits), `pin_number` as `pin number is <value>`, and `passcode`,
`cvv`, `cvc` and `security_code` (with, for example, `pass_code`, `cvv_2`, `cvc2`,
`cvv_code` and `cvc_number`) as `<label> is <value>` (3-8 digits). An `ssn`, `ssn_number`,
`ssn_no` or `social_security_number` key states an SSN with its dashes optional. A card
number is found under any key. So `{"pin": "4471"}`, `{"pin_code": "4471"}`,
`{"badge_pin": "4471"}` and `{"ssn": "123456789"}` are `high`, and `{"pin": "560001"}`,
`{"pincode": "560001"}` (a postal code), `{"pin_count": 4}` and `{"pin": "A1"}` are not. A
connector pin in a config (`{"pin": 115}`) reads as a PIN, as `GPIO pin: 115` does. A key
whose last one or two words are an assignment word (`password`, `db_password`,
`dbPassword`, `client_secret`; a bare `pwd` key in a JSON value is a working directory and
not one, while `PWD=...` in free text still reads as an assignment) states its string value
as `password: <value>` when the value is one token of 8+ characters holding a letter and a
digit and is not a reference (`env:NAME`, `vault:PATH`, `secret:NAME`, `ref:NAME`, an
all-caps `$NAME`, `${NAME}`, a value that opens with `/`, a segment, then `/`, such as
`/etc/key1`, or one opening `~/`, `./` or `../`; a base64 secret of that shape reads as a
path and is missed). A URL is never a reference, since a webhook or a presigned URL is the
secret itself, so a URL that only names where a secret lives reads `high`, as does an ARN
that names one (its `secret:` part reads as an assignment). A relative path without one of
those prefixes (`src/app1`) still reads as a secret. A quote, comma or semicolon in the
value does not cut it short. So `{"db": {"password": "hunter2xyz"}}` and
`{"password": "admin:Passw0rd"}` are `high`, and `{"password": "required"}`,
`{"password": "********"}`, `{"api_key": "YOUR_API_KEY"}` and
`{"api_key": "env:OPENAI_API_KEY"}` are not. Any other key labels nothing. `reads_high`
reads the same pairs in raw JSON text, such as a chunk of an object value, when the value
is one quoted token or digits and dashes. The sweep's prefilter is a superset of this key
rule, not a copy: it selects a key that ends in a label or a credential word, so it may
select a few non-secret rows (`spin`, `unpin`, `ATMPIN`, `{"password": "required"}`), which
the detector, comparing whole key words, leaves unlabelled; each costs a re-check on the
sweep's passes within its window. The sweep reads the bytes its writer stored in `value`,
where a dotted key such as `{"security.code": "5512"}` keeps its words, and also the object
in `value_json`, which an import may fill with more than `value` holds.

A caller-supplied level wins for the stored label. Detection is
`LOOM_MEMORY_SENSITIVITY_AUTODETECT`.

The readers that send a value to a model still check the value itself
(`value_reads_high`): consolidation, the profile fold, the structured profile, the existing
memories an extraction prompt shows, `observe_extract` and the entity extractor leave out a
value that reads as `high` even when its writer labelled it `low` or left it unset. The
curator's [model step](curator.md#the-model-step) does the same with the cut text of a
pending proposal, the part it would send (`reads_high`). Its
[question walk](curator.md#a-report-as-a-question) sends neither the embedder nor a
model a missing-knowledge report whose whole text reads as `high`, and its
[draft step](curator.md#the-draft-step) sends no passage that reads as `high` and keeps
no drafted answer that reads as `medium` or `high`. This fails closed by design.

A `high` row is never embedded (`is_embedded` in `server/memory/domain/memory_types.py`), so
no search leg returns it. The other reads that could serve its value follow three rules:

- Left out: the `anchor_first` and `recent_first` tiers, `memory.related`'s excerpts,
  `memory.chain`'s excerpts and the quotes of its edge sentences, `memory.aggregate` (no
  group key or filter match on a `high` value), `profile.render` and the `memory.stack`,
  context pack and MCP primer built from it, `memory.ask`'s bridge hop and stale-fact
  masks, `conflicts.propose_revision`, `namespace.validate`'s checks that quote a value, a
  search's duplicate substitution (a `high` canonical is not seated in its
  duplicate's place), the profile fold and the structured profile, the entity graph (a row
  written as `high` projects only the entities its writer declared, and the entity
  extractor never sends it to its model, nor an unlabelled value that reads as `high`; for a fact
  `memory.set_from_messages` extracts, the declared entities are the extraction model's,
  read from the same turn), the entities of a `high` row in `memory.list`, `memory.related`
  and the graph walk's recency seeds, the candidates `procedure.match` reads, the bodies
  `procedure.list` summarises and the bodies `bodies: "unit"` reads from `loom.memory` (each
  read leaves `high` rows out before it picks a row, so another identity's `high` row of a
  key never hides the plain one; a shared row's copy, which holds no label, is checked by
  its text, below), the existing memories an extraction prompt shows the LLM (labelled
  `high` or reading as `high`), the observations `observe_extract` sends its model (labelled
  `high` or reading as `high`: capture writes them unlabelled), the entities a period
  digest copies from its sources and `namespace.taxonomy` counts, and a session digest's key
  facts that read as `high` (left out when the digest is written, listed by
  `memory.digests` and sent to the outcome judge, so a digest an earlier build wrote is
  covered too) and a run's goal and final response (left out of the outcome judge's prompt
  when one reads as `high`). A period row an earlier build wrote keeps its `high` sources'
  entities until it is written again:
  `loom period-digest --org <org> --namespace <ns> --rewrite --apply`
  does that (one model call per period, at most `--max-identities` identities and
  `--max-periods` periods each per run). A row the sensitivity sweep labels `high` after the
  extractor ran (one written unlabelled, or arriving that way through `memory.copy_to` or an
  import) keeps the entities mined from its value on the row, not served by those reads. A
  row re-set as `high` through `memory.set` carries only its declared entities. Either way
  the row keeps the graph edges of the entities on it and no other: those an earlier
  version's text gave the graph end. The edges it keeps are walked by `facts.traverse` and
  `facts.path`, as by `memory.backlinks` (which names a `high` key's shared entities and
  neighbours from them), `namespace.summary`'s top entities, `memory.outline`,
  `namespace.taxonomy`'s communities, the graph export and search's graph mode and
  expansion.
- Listed without the value: `memory.list` (no value or hash, `value_truncated: true`, and
  `contains` does not search it), `conflicts.list`, `memory.proposals`, `memory.suggestions`
  (an empty excerpt for a `high` end, and an empty reason and quote when either end is
  `high`), and the preview of a `memory.move` dry run.
- Read by key and audited: `memory.get`, `memory.get_by_id`, `memory.bulk_get`,
  `memory.history` (one row per version it serves of a row with any `high` version, since
  the version before a sweep labelled the row holds the same value unlabelled; a redacted
  version, which served no value, is not) and `memory.evidence` each write a
  `memory.sensitive_read` row. The admin dumps `namespace.snapshot` and `erasure.export`
  carry `high` rows on purpose and write one per row. `loom instance export` is an
  operator's dump, like `dev/backup_loom.py`: it reads the deployment's stores with its
  own credentials, carries `high` rows into its owner-only bundle, and writes none. The
  same export over the API (`instance.export`) answers only a token that wields
  `platform_admin` ([above](#who-wields-platform_admin)), on a deployment with auth on; it stores the
  bundle in ClickHouse for its retention, which only `instance.bundle.get_part` serves,
  and writes one `instance.export` audit row for the whole bundle and one
  `instance.bundle.get_part` row, by transfer and part, for each part read. A bundle's
  bytes stay out of every diagnostic and the replay cache. An erasure in any of its orgs
  drops it whole. A conversation row has no label, so `erasure.export` labels `high` a
  turn or thread whose text reads as high and audits it the same way. `memory.copy_to`
  and `memory.cross_promote` read a `high` row by key and copy it to another namespace
  with its label; each writes its own audit row (both are `audit=True` ops), which
  records the copy.
  `memory.get` (with or without a time field), `memory.get_by_id`, `memory.bulk_get` and
  `memory.history` never serve a `high` row past its retention window, and a key labelled
  `high` in any version is `high` over its whole history
  ([past-time reads](../features/memory/past-time-reads.md#what-a-past-time-read-never-returns));
  `memory.evidence` still does until the sweep. `memory.bulk_get`, like `memory.list`, serves any other row past
  `expires_at` until the expiry sweep.
  A refusal writes no audit row, so the 409 `PRECONDITION_FAILED` of a write that carries
  `if_match_sha256` (`memory.set`, `memory.update`, `memory.update_by_id`, `memory.amend`,
  `memory.move`, `memory.apply_everywhere`), of `memory.verify` and of `stewardship.review`
  carries no hash of a `high` row: `detail.current_sha256` is empty, and the hash comes
  from a read by key. Nor does a write's receipt: any viewer of the namespace reads the
  audit log (`audit.list`), so the `memory.set`, `memory.update`, `memory.update_by_id`,
  `memory.bulk_set`, `memory.append_batch` and `memory.revision` rows of a `high` row
  leave `content_sha256` out (`sensitivity.receipt_hash`), and a `memory.amend` row keeps
  none. An audit row built from an op's input (`audit.input_subject`) keeps every value it
  does not name in clear as its length alone, at any depth: a text, a list, a free-form
  object, a credential and an argument named for a SHA-256 (`if_match_sha256`,
  `approved_sha256`). It keeps no hash, so a `memory.apply` preview that searches for a
  `high` row's text leaves nothing a viewer below the tier can test a guess against. The
  rows of `decision.review` and `knowledge.suites.submit_results` keep no content hash.
  Rows a handler builds itself keep no unkeyed hash of a short text either. A closed
  triple's fact (`triple.follows_row_supersession`), a repository group's description,
  the note of a decision (`skill.decide`, `knowledge.draft_decide`,
  `namespace.confirm_ontology`), a namespace guide's text and a vocabulary term's
  description and usage notes keep their length. An alias's person and address and an
  address typed into an SSO connection's email domains keep a hash keyed by the root
  secret and bound to the org (`audit.keyed`), and a removal's requester address one bound
  to the namespace. A row an earlier build wrote keeps its hash. A row keeps an unkeyed
  hash only where a caller sends it back, a server reader compares it or no one can guess
  the value, for example a `memory.set` receipt's `content_sha256` below `high`, the
  `content_sha256` of `skill.save`, `skill.fork` and `skill.delete`, the `fingerprint` of
  `memory.change_request`, the `digest` and `params_digest` of `live.leg`, a speaker
  erasure's `person_sha256`, and the events whose reader compares a stored row's content
  hash: `memory.restates_flagged`, a copy rule's run, `memory.unsupersede`, and the
  proposal events `memory.proposal_accept`, `memory.proposal_reject` and
  `memory.proposal_reopen`. `_HASHED_ON_PURPOSE` in `tests/unit/test_ledger_withheld_text.py`
  lists each one an op's declared `audit_subject` keeps, with its reason.

Raw evidence has no caller to label it, so the text decides (`reads_high`, whatever
`LOOM_MEMORY_SENSITIVITY_AUTODETECT` says). A passage whose text reads as high (any
high shape: a credential, card number, SSN or stated PIN) is stored as written with no
vector, and its text is never sent to the embedder. Every read that ranks passages reads
only those with a vector (`embedding_dim > 0`), so no search leg returns it.

- Chunk writers: a verbatim chunk in `loom.memory_chunks` (a conversation chunk
  `memory.set_from_messages` writes, a chunk of a long `memory.set` value, a chunk
  `memory.import_evidence` writes) is held this way. Chunks overlap and can be cut
  through a key, and a chunk that holds only a key's head or tail does not read as one
  on its own. The conversation and long-value writers check the chunked text once, plus
  one chunk past its end for a key that crosses it, in a worker thread, and also hold
  every chunk whose character range overlaps a high shape, and every chunk whose own
  text reads as high (a chunk can start inside a word, where a pattern's word boundary
  falls). A private-key block reads as high from its header to its closing line
  (without one, through the base64 characters, line breaks and `Proc-Type:` /
  `DEK-Info:` lines after the header, so prose ends it), so every chunk its body covers
  is held, though a body line does not read as a key alone. A chunk of a long
  `memory.set` value is held by the value's text, as a conversation chunk is, whatever
  its row's label; a `low` row stays findable through its own embedding.
  `memory.import_evidence` applies the same rule to each session's text rebuilt from its
  imported chunks: the chunks in `chunk_index` order, each one's overlap with the chunk
  before it dropped (a repeat of at least 50 characters; chunks with no overlap are
  joined whole), and a gap in `chunk_index` starts a new text. The hold is read over
  every chunk of the call that has content and a session id, before the call drops a
  chunk for a blacklist pattern or leaves one out for a text a previous deletion
  refuses, and again over the chunks that are left after each of those two steps that
  drops one. A chunk held in any of these reads is written without a vector: a chunk the
  first read joins with a dropped one keeps the hold for the key they share, and a
  dropped chunk that shared its index with another text leaves one text where the
  session had two.
  Imported chunks have no
  minimum length, so a key can run through a whole chunk; every chunk a key in the
  rebuilt text touches is held, and a private-key block with no closing line holds every
  chunk its body lines cover. A session written by two calls can hold two texts at one
  index, which leaves no single text to rebuild, so each chunk of such a session is held
  when its own text reads as high, or when it and a chunk at the next index that
  it overlaps (a repeat of at least 50 characters) make a text where a key touches it;
  two chunks with no overlap are not joined. Each read takes such a session this way, so
  a key cut between two of its chunks that do not overlap is held only by a read after a
  drop has left one text at every index and both chunks in the call. The check reads one
  call's chunks only (at
  most 256), so a key cut at the boundary between the last chunk of one call and the
  first chunk of the next reads as high in neither, and both chunks are
  embedded. `loom import` sends each session's chunks whole in one call, so only a
  session of more than 256 chunks can still hit this gap. `memory.get` on a `chunk:` key
  leaves out a neighbour with no vector, as it leaves out one that reads as high, and
  audits a key read of either.
- Digests and turns: a session digest whose text reads as high is written without
  a vector. A `conversation.append` turn that reads as high is stored as written in
  `loom.conversations` and gets no row in `loom.conversation_embeddings`, which keeps it
  out of vector search. `conversation.save_message` answers
  `reason: "high_sensitivity"` for such a turn, so the saved search never indexes it.
- Compaction: `conversation.compact` leaves such a turn out of its window: it stays live
  and is never sent to the summarizer. A summary that reads as high anyway is
  refused (`reason: "summary-high-sensitivity"`) and tombstones nothing; the window
  stays the same while its turns are live, so a retry most likely gets the same refusal.
- Provider rebuild: a chunk, digest or turn embedding whose text reads as high is
  staged without a vector, which covers one an earlier build embedded. A memory chunk stored
  without a vector whose own text is plain is read with the run of its session's live chunks
  around it: outward while a chunk has no vector, plus the first chunk with one on each
  side, within the most chunks one write call stores. It stays without a vector when a key
  in that joined text touches it. A writer holds every chunk a key covers, so the held
  chunks are contiguous and the key's header is inside the run: a chunk its writer held as
  part of a cut key stays held whichever page its neighbours land on, however many chunks
  the key spans. Any other row stored without a vector (a failed embed, or a row an earlier
  rebuild staged while its org's model calls were off) is embedded. Verification reads the
  text of every row left empty whose source held a vector and accepts those that read as
  high.
- `loom reembed` re-embeds only rows that have a vector, and keeps a conversation turn
  that reads as high on its old model, which search does not read, until
  `--delete-old` removes it (a memory row's vector follows its sensitivity label).
  `loom reembed --in-database` runs the embedding inside ClickHouse and cannot check the
  text, so it re-embeds such a turn too.

Chunks, digests and turn embeddings that an earlier build embedded keep their vector, so
the reads that serve passages check their text too. That check reads each passage's own
text, so a chunk an earlier build embedded that holds only the head or tail of a key cut
at a chunk boundary does not read as high and stays searchable until it is
rewritten:

- Left out: `memory.search`'s `chunk` and `summary` hits (and so what `memory.ask` hands
  its model and the context pack built from search), the chunks `memory.ask` injects for
  an identifier or a session date, the raw turns `memory.ask`'s literal completion,
  deep-evidence pass and when-evidence pass add to its prompt (literal completion still
  counts such a turn as a statement), the neighbours `memory.get` stitches around a `chunk:`
  key, and the hits of `conversation.search` and `conversation.search_saved_messages`
  (both rankings, each turn checked whole before its excerpt is cut). The `memory.ask`
  lookups and the session search ask for two spare rows, so up to two held-back passages
  do not leave a page short; the chunk leg already over-fetches. The summary leg asks for none, since a spare
  row costs a granule of vectors on every search: a held-back digest leaves it one hit
  short.
- Listed without the text: `conversation.list_saved_messages` shows an empty
  `content_excerpt` for a saved message that reads as high (one an earlier build
  saved), and `conversation.threads` shows an empty `last_content_excerpt` for a thread
  whose last turn reads as high, and an empty `title` for a title that reads as
  high. Both listings check the excerpt they show and 1,024 characters past it, so a key
  that crosses the cut is caught. `memory.digests` shows an empty `summary_text`, and
  `memory.outline` an empty `headline`, for a session digest whose text reads as high
  (one an earlier build wrote), and `memory.digests` leaves out key facts that read as
  high. The conversation titler never sends a turn that reads as high to its model and
  never stores a title that reads as high: it marks the thread `title_refused` in its
  metadata instead, as it does a thread whose first eight user and assistant turns all
  read as high, and later passes skip it. A thread with fewer such turns stays unmarked,
  so a plain turn that arrives later gets it titled. New `metadata` from
  `conversation.update` or `conversation.create` replaces the mark, and the titler then
  asks its model once more and marks the thread again.
- Read by key and audited: `memory.get` on the `chunk:` key of a chunk that reads as high
  serves it and writes a `memory.sensitive_read` row.
- `memory.export_evidence` leaves out the chunks and digests linked to a key with any `high`
  version, those whose text reads as high and chunks stored without a vector (which
  includes a chunk holding only part of a key), unless asked with `include_high` (each one
  it then releases is audited). `bodies: "source"` leaves out a passage whose text
  reads as high.

Other raw text is served to readers of the namespace, or sent to a model, as it is: a
caller-labelled `high` value that shares a chunk with a plain row (a chunk is held back by
its own text, not by the rows it holds), a shared row's clip (the excerpt of its value
that `memory.promote` wrote, served in every `bodies` mode but `none` and cut further under
`excerpt` unless it is typed `decision`, and kept by a copy that reads as high),
a shared row's copy that `bodies: "unit"` and `"source"` serve whole when its source row
is labelled `high` or deleted with `memory.delete` after the promotion and the copy's text
holds no high shape (a copy holds no label of its own and stays promoted until an admin
demotes it or an erasure of its source's user or namespace tombstones it; only a definition
is withheld on its source's label or deletion), the digest lines of the runs manifest, what the
session-summary draft (the conversation turns), the period-digest draft and the outcome
judge (session digest text) send their model,
`memory.recall`'s raw turns, a title a caller set with `conversation.create` or
`conversation.update` as `conversation.get` serves it, and a thread's own turns as
`conversation.get` and `conversation.list` serve them. Those two read one thread by its id
under the caller's read scope, as the thread's participants read their transcript, so they
serve each turn as written. Raw text is stored as written, and erasure removes the chunk,
digest, message and embedding rows whole.

Search demotes labelled rows on questions that did not ask for a contact detail or a bank
account (`LOOM_MEMORY_SEARCH_SENSITIVITY_DEMOTE`).

The detector runs on `memory.set`, `memory.bulk_set`, `memory.update` and extraction when
`LOOM_MEMORY_SENSITIVITY_AUTODETECT` is on, and reads the decoded value (`detector_text`): each
key and scalar of the stored JSON on its own line, so a token after a newline, or a quoted
password, keeps the word boundary it matches on, and a secret held in a key is seen. Lines
are joined by a separator no pattern crosses, so two scalars never read as one: a config
object (`{"password": "required"}`, a form label `Password:` before the next key, a list of
numbers) reads as the stored JSON always did. Text that has no level of its own, or carries
one a later sweep may not have set yet, is checked whatever the setting (`reads_high`, which
also reads text holding JSON, such as a chunk of an object value, with its string escapes
undone): `memory.export_evidence` (chunks, and digests with their key facts decoded),
`bodies: "source"`, the shared copy in `loom.shared` that `bodies: "unit"` and `"source"`
serve whole (also read decoded, as a stored value is, since each reading sees a shape the
other misses; a copy that reads as high keeps its clip, which no check reads), the
observations `observe_extract` sends its model, the entity
extractor's input, the existing memories an extraction prompt shows, the rows
`memory.consolidate`, the profile fold and the structured profile send their models, and a
session digest's key facts when written, listed by `memory.digests` or read by the outcome
judge, a run's goal and final response when the outcome judge reads them, and the chunks,
digests and turns above when written and when served. The
`sensitivity_sweep` worker (on, daily) labels the rows from paths that skip the detector:
a new version per row and, for `high`, tombstoned embedding rows and entity vectors. Until
the sweep labels it, an unlabelled row that holds a high shape (a credential, card
number, SSN or stated PIN) is embedded like any other, so search serves it, and
`memory.ask` can send it to its model; the conflict resolver reads every row and peer for a high shape before its prompt and sends none that holds one.
The worker reads only the trailing window and the shapes in
`LOOM_SENSITIVITY_SWEEP_SHAPES` (`credential` and `email` by default); the historical
backlog and the shapes the worker leaves out (by default IBAN-only rows, shape `other`,
and phone-shaped rows) are cleared by the operator's `loom sensitivity-sweep --apply`,
which pages through its whole scope until `--limit` candidates are found, in pages of at
least `LOOM_SENSITIVITY_SWEEP_MAX_ROWS_PER_PASS` keys. The sweep reads unlabelled rows
only: a row already labelled `medium` that also holds a `high` shape stays `medium` until
it is set again with `sensitivity: "high"`.

A worker pass is bounded:

- It reads its window in the table's sort key order, in pages of
  `LOOM_SENSITIVITY_SWEEP_MAX_ROWS_PER_PASS` keys, until that many candidates are found,
  `LOOM_SENSITIVITY_SWEEP_PAGES_PER_PASS` pages are read, or half the pass deadline (450 s
  at the default daily interval) has passed. A pass cut by that time applies what it found,
  stores its cursor and reports `truncated`, so the next pass starts where it stopped even
  when the pages cost more than the deadline allows.
- It starts at the agent the pass before stopped in. When it reaches the window's last row
  with pages left, it goes on from the first key up to where it started, so the rows that
  sort before its cursor are read in the same pass rather than left to age out of the
  window. A full page of current unlabelled rows inside one agent that gives nothing to
  label moves the pass past that agent, so one pass crosses up to its page cap of agents
  whose selected rows the detector leaves unlabelled. A page with a key whose only
  matching version is an older one (a row the sweep labelled, or deleted, before the parts
  merge) gets no current row for that key and does not count. Once the pass has read
  every other key with pages left, it reads the rest of each agent it moved past. The
  cursor names no key inside an agent, so each pass reads the same pages of that agent:
  a row behind more than `LOOM_SENSITIVITY_SWEEP_PAGES_PER_PASS` x
  `LOOM_SENSITIVITY_SWEEP_MAX_ROWS_PER_PASS` selected-but-unlabelled keys of its own agent
  is not reached by the worker until those keys leave the window. `loom sensitivity-sweep
--apply` reaches it.
- A pass that labelled rows, or left a candidate in the agent it stopped in because its
  head was gone or had moved since the scan, leaves its cursor at that agent, so the next
  pass reads it again and the newer head with it. Under Postgres a head whose delivery is
  parked reads as moved until the delivery is retried (`parked_deliveries`). A pass that
  labelled nothing leaves its cursor past that agent when its candidates in that agent all
  failed to apply, or when it found none and its last page had a key with no current row
  in that agent, the case of older versions waiting for a merge. So a row that fails every
  time, or a run of such versions, is read again when the sweep comes back round to it. A
  key with no current row in an earlier agent on that page sorts before the cursor, so it
  does not move the cursor past the agent it stopped in. A pass whose last page was an
  ordinary one, even one that crossed into the next agent, leaves its cursor at the agent
  it stopped in, and failures in an earlier agent leave the cursor where the pass
  stopped. A cursor that names an agent too long for its 4,096 characters, at or past it,
  is past its namespace (or org) instead, so that agent's remaining rows wait until the
  sweep comes back round. The cursor, in `loom.worker_status`, holds the org, namespace
  and agent only, so it names no user or memory key that would outlive an erasure.
- Its ClickHouse filter selects only the shapes in `LOOM_SENSITIVITY_SWEEP_SHAPES`
  (`credential` and `email` by default; every high shape, a card number, SSN or stated PIN
  included, counts as `credential`), and within them only what the detector can label: a
  card is a lone 15- or 16-digit group or a printed grouping with a network's leading
  digit, a credential word is an assignment (`password=` and eight characters of a value),
  and `PIN` or `PIN code` takes a 3-5 digit value. So epoch timestamps, 19-digit ids,
  prose that names a credential word (`I forgot my password`) and postal codes
  (`PIN: 560001`) are not selected.

A redaction (`memory.redact`) scrubs the version it names, that key's derived rows, and
every version of the user's profiles whose trace names the memory: the structured profile
and the free-text fold's `consolidated_profile` name the memories they read in their trace
(`profile.fold:<label>:<memory ids>`), and each version whose trace names the redacted
memory is scrubbed with its key's derived rows, the live one included. The trace names the
memory and not its version, so a profile built from another version of it is scrubbed too.
The named version and every profile version reached are scrubbed in one statement per
version table, so the redaction issues two mutations however many profile versions name the
memory, and a third when a shared copy promoted from the key holds the text. The cached
answers and ask precedents whose window held a scrubbed profile key or a shared copy's key
are deleted with those of the memory's own key. A window records bare keys, and every user's
profile has the same key, so this reach is org-wide: one redaction clears every cached
answer and precedent in the org that rendered any user's profile, in every namespace, and
each profile key reached adds one deletion per table. A profile version whose trace names no
memory ids (`profile.fold:<label>` alone, as a build that does not record its sources writes
it, including an older build during a rolling upgrade) is not reached and keeps the text
until the user is erased. A lock on a profile key reached refuses the redaction before
anything is scrubbed, as a lock on the memory's own key does. A scrubbed live profile is
left out of `profile.render`, `profile.structured` and profile search, and so of every pack
and primer, until the worker rebuilds it from the user's current facts; the fold rebuilds
`consolidated_profile` only on its own schedule, and never for a user below its minimum
memory count or in a namespace that has turned the fold off.

A structured profile is served only from a row written as `worker:structured-profile`, an
actor kind no token maps to, so a caller cannot forge one
([memory invariants](memory-architecture.md#invariants)).

A document a registered document source's sync wrote carries the actor
`worker:knowledge-source-sync` and the class `imported`. No token maps to that actor
kind, so no request can write a document that reads as synced from a source: a source's
documents are those tagged `source:<name>` with that actor, and only the sync worker
writes, rewrites or retires them. The worker opens a source's credential only for its
own turn; a credential that does not open stops the turn with `credential_invalid` and
nothing is fetched without it. It retires a document only when a complete full listing
no longer has the file and a lookup of that file reports it gone, trashed or out of
every folder of the source (for a tracker project's documents: a list read whole, every
project on every page, and a lookup reporting the document not found, trashed, archived
or in none of the source's projects), when the document sits at an address that is no
longer its file's, or for good when a person removes the source with its documents
(`knowledge.source.remove` with `delete_documents`, refused over MCP); never on a fetch error or a recording its meeting store stopped
listing, and never touches a live document another
writer or source holds ([document sources](../features/knowledge.md#syncing-a-source)).
Any holder of a writer grant on the namespace may still `knowledge.delete` a synced
document, as any other; while its item is still in the source, a later turn writes it
again (a folder's next full listing, a project's next turn). A meeting store's token goes only to that
store's own hosts, a transcript download's link included
([recordings](../features/knowledge.md#a-recording-source)).

## Audit log

`emit` in `server/observability/audit.py` writes `loom.audit_log` rows. `row_hash` is
SHA-256 over the canonical JSON of timestamp, event type, org, namespace, actor, subject
and request id. Every memory write leaves a hash-only row; ops that declare `audit=True`
leave one per successful call. An op whose input carries a credential (a tracker source's
password, a repository's access token) declares an `audit_subject` that leaves it out, since
the audit log outlives the source, the repository and every erasure.

The `audit_verifier` worker recomputes the hash of every row once its window has
closed, oldest window first under a durable watermark, and seals closed windows into
`loom.audit_checkpoints`, chained by `prev_checkpoint_hash`, so a deleted row shows as a
short recount. The chain is over windows because per-row chains fork under concurrent
writers. A checkpoint also seals the window's read receipts and carries a note signed with
the [audit key](#audit-key). An erasure and a revocation purge mark each receipt before
they delete it and retention's reach is marked ahead of it, so a recount tells a lawful
removal from tampering. An audit insert that fails is logged and fails only the two ops that depend on
their record (a `memory.restore` that undoes a retirement, and `namespace.restore`;
[audit limits](../features/observability/audit.md#limits-and-failure-modes)).
Settings, the verifier's reports and offline verification are in
[audit](../features/observability/audit.md).

## Erasure

`erasure.request` runs a checkpointed saga over every table that can hold a user's or a
namespace's content, including federated backends (Langfuse and ClickStack;
`server/erasure/app/backends.py`) that fail closed. It ends in a residue census; any row in
scope, a tombstoned one too, fails the saga. The saga, the census registry and the rule for new tables are in
[memory architecture](memory-architecture.md#erasure-saga); the caller's view is in
[retention and erasure](../features/memory/retention-and-erasure.md). Erasure and audit
hashing are engineering primitives, not a compliance guarantee.

The [analytics export](../operations/analytics-export.md) copies rows to a store erasure
does not reach (an S3 bucket a warehouse loads), as `loom export --out` does with a
namespace's memory ([copying a namespace](../operations/okf-sync.md)). It is therefore an
allowlist of aggregate and registry columns with no memory content and no stored person
identifier: users and sessions leave as distinct counts only, and
`tests/integration/test_analytics_export_live_ch.py` pins each entity's exact column list.
Org, namespace and agent names always leave as a keyed reference SipHash-2-4-128, because a
personal namespace carries its owner's email and self-signup a username. The hash is a
pseudonym the key's holder can recompute, one string has one hash in every org and column,
and erasure in Loom does not reach rows already exported. The key (32 characters or more) is
in a Secret only the export's pod reads; ClickHouse's query and debug logs record it as a
bound parameter, on Loom's server and on any warehouse server that joins with it. The
bucket's write role is bound to the export's own Kubernetes ServiceAccount, not to the web
pods, and the upload never replaces an object.

[Adoption telemetry](../features/observability/telemetry.md#self-hosted-adoption)
is enabled by default and reads 12-hour windows from the ordinary request ledger.
It sends deployment-wide counts and a reporting UUID derived from the storage
authority's deployment ID to the Loom HTTPS collector. Reports include eligible
namespace contact domains, which can come from self-reported addresses. The public
directory uses aggregate activity for those domains from snapshots sent every 30
minutes and from the complete-day activity in each day's second 12-hour report.
Set `LOOM_ADOPTION_TELEMETRY_ENABLED=false` to stop all adoption reporting. The
collector is outside Loom's erasure boundary. Verified company attribution uses
a separate warehouse enrollment record.

## Environment tiers

A deployment states its environment tier in `LOOM_ENVIRONMENT_TIER` (`production`,
`staging` or `development`; a platform admin's live setting), and a document source may
state its own (`tier`; none takes the deployment's). A source whose tier differs from
the deployment's runs only on a namespace admin's recorded override
(`server/core/environment_tier.py`):

- **The check.** An unset deployment tier checks nothing (`unchecked`); a source with no
  tier takes the deployment's (`inherited`); equal tiers `match`; an override recorded for
  exactly this pair of tiers lets the source run (`override`); anything else is a
  `mismatch`. An override binds to its pair: one recorded on a `staging` deployment for a
  `production` source lets nothing run on a `development` one, and an override that does
  not read back is none, so a mismatch stays held.
- **Adding.** `knowledge.source.add` of a source whose tier differs refuses it with 422
  `tier_mismatch` naming both tiers, unless the call carries `tier_override_reason`, which
  only a namespace admin may give (403 `admin_required` otherwise) and only a person: MCP
  serves no add, and refuses an update that carries the field as `OP_NOT_ON_MCP`.
- **Updating.** `knowledge.source.update` with `tier` alone (`tier_alone` otherwise), for
  a namespace admin, stores the tier it is sent, a mismatch included: the source is then
  held. A reason sent with it records an override for the new pair; a stored override for
  another pair goes. A request narrowed to an audience counts as no admin's, as on an
  add: it records no override (403 `admin_required`) and is answered no reason.
- **Holds.** A held source's sync turns, source media jobs, change-notification renewals,
  worker claims and uploads stop before any upstream call or write ([a source of another
  environment tier](document-sources.md#a-source-of-another-environment-tier)), and it
  reads `blocked` with `tier_mismatch`. A change of `LOOM_ENVIRONMENT_TIER` rewrites
  nothing: every turn and claim checks again.
- **Who sees the reason.** List and inspect show every reader the check, both tiers and
  the override's actor and time; the reason itself only to an admin of the namespace. The
  source row keeps the reason until the source is retired, which clears it.
- **Audit.** The add and update audit rows name the tier and, for a granted override, its
  tiers, actor and time with the reason as a SHA-256 and a length
  (`environment_tier.override_audit`), never its text. The [governance
  journal](../reference/governance-journal.md) records a change of a source's tier as both
  restrictive and widening, since its effect follows the deployment's tier, and an
  override recorded or dropped as widening or restrictive, without its reason.

A [live source](../guides/live-clickhouse-registration.md#environment-tier) carries a tier
the same way (`server/live/app/registration_tiers.py`):

- **Adding.** `live.source.add` takes `tier` and `tier_override_reason` (the op is a
  namespace admin's already, and MCP does not serve it): a tier that differs from the
  deployment's is refused with 422 `tier_mismatch` without a reason, before the checklist
  contacts the target. A re-add without `tier` keeps the stored tier and its override, and
  `''` takes the deployment's.
- **Holds.** A held live source serves no call. Each of its legs answers `unavailable`
  with reason `tier_mismatch` (a `live.query` call, a search's live leg, a probe, a
  catalogue refresh) before any budget draw, credential or upstream request, and a
  search's leg takes no place under its source cap and no share of its rows; the
  `live_registration_check` worker neither checks nor probes it, writes nothing for it and
  counts it in `loom.live.registrations_tier_held` alone; a cards run reads no value; and
  `live.source.check`, `live.source.rotate` and `live.source.approve`, whose checks would
  reach the target, are refused with the same 422. Its catalogue card stays, its state
  `not_syncing`: the card names what exists in the namespace, and each call says why it
  serves nothing.
- **One override per deployment.** A row holds one override, bound to one pair of tiers.
  Two deployments of different tiers that share a store read the same row, so at most one
  of them runs it on an override: register one live source per deployment instead.
- **Who sees the reason, and audit.** `live.source.list` shows `tier` and `tier_check` as
  for a document source, the reason to the namespace's admins only; the add's audit row
  holds the tier before and after, and the reason as a SHA-256 and a length. A remove
  writes the removed row without the override, so its reason goes with the source; a
  namespace erasure deletes the rows.

## The SQL surface

The [SQL surface](../reference/sql-surface.md) lets an org's own SQL user read a
tenant's memories, history, conversations, request ledger and runs through six versioned
views. It is the one place a principal outside Loom's request path reads Loom's tables, so
its isolation lives in ClickHouse:

- A grant names its views: `loom sql-access grant --views` gives the user `SELECT` on
  exactly the views named, with ClickHouse's own grant on each view, over the namespaces
  of its scope rows. A grant of the runs view alone on a member's personal namespace serves
  that namespace's run rows and no memory or conversation stored there. The runs view
  carries a run's identity, status, times and grade and the number of memory keys it
  reported: no goal, request, response, metadata, memory key or grade reason. The command
  takes away the views a user is not to read before it writes the scope rows, grants last,
  reads an existing user's views back and takes away any that another grant gave
  meanwhile, so a step that fails leaves fewer views or a narrower scope than the command
  named, never a view or a namespace it did not name. Two grants of one user at once are
  the exception: each writes the scope rows from the scope it read, so both sets of
  namespaces can stay granted until the next `grant`. A
  grant that names no view gives a new user the five views
  other than the runs view and leaves an existing user's views as they are; it refuses a
  user whose views it cannot read.
- The user holds `SELECT` on those views and nothing else, under a `readonly = 1` profile:
  a statement changes no setting but four that leave a view's rows as they are, since an
  overflow mode or a table filter could cut a view's own filter short. The profile holds
  the deleted mask, the query and condition caches off, the `FINAL` modes, every overflow
  mode `throw` and predicate push-down off, and the
  `insights.query` ceilings except its result caps. Each view is `SQL SECURITY DEFINER`,
  so the user never needs, and never has, a grant on a base table.
- A caller's filter runs on what a view returns, never on the rows it leaves out: a
  filter that raises an error on a value (`toUInt64(memory_key)`) would otherwise quote
  another tenant's. ClickHouse plans a `SQL SECURITY DEFINER` view sealed, and the profile
  holds `query_plan_filter_push_down` and `enable_optimize_predicate_expression` off.
- Each view admits a row only when `loom.sql_access` grants its `(org, namespace)` to
  `currentUser()`, which ClickHouse sets from the login and a statement cannot change. A
  user without a granted row, Loom's own users included, reads nothing: the views fail
  closed.
- A namespace classified restricted in `loom.namespaces` or `loom.code_repos` is in no
  view, whatever the grant: every admitted read of one writes an audit row, which a view
  cannot. Under the Postgres authority both are the Postgres heads' mirrors, and the
  `code_repos` mirror holds no sealed fetch token. The code repo configuration is outside
  ClickHouse, so `loom sql-access` checks it instead: it refuses a grant naming one or a
  wildcard reaching one, and `list` names a grant that a later configuration makes reach
  one.
- The views apply the listing rules of [Sensitivity](#sensitivity) in SQL: a `high`
  row's value and hash, a redacted value and every value of a key that was ever `high` are
  NULL, rejected and deleted rows are absent. A conversation turn has no label and is
  served as written, as `conversation.get` serves it. The memory and conversation views
  read the tables erasure deletes from, which the
  [residue census](memory-architecture.md#erasure-saga) counts; the ledger views keep
  their rows with the erased user's identity scrubbed.

Why a scope table and not one row policy per user: ClickHouse ORs a table's permissive
policies, so a policy per user on every view needs one more policy `TO ALL EXCEPT` every
surface user, rewritten at each grant, and a missed rewrite widens a view for every
other user. The scope table is one row per grant behind one fixed filter in each view,
and a grant or a revocation is an insert. `insights.query` keeps its signed policies:
there the scope comes from the caller's token on each statement, not from the login.

## Model endpoint posture

A model call carries tenant text: a memory or a document's chunks to embed, a search's
candidates to rerank, a transcript to extract from. Before the model client sends a
request, its request hook (`server/clients/_http.py`, on every request and on every
redirect hop it follows) asks `server/llm/endpoint_posture.py` whether the call may go:

- **Posture.** An endpoint whose scheme is not `https` is plain HTTP: anyone on the path
  reads what is sent. An https call with no credential (no `Authorization` header that
  carries one, no provider key header) is keyless: the endpoint answers whoever reaches
  it. A credential in the URL's query string is not a key: such an endpoint takes a
  restricted call only with a header key or an allowance.
- **Restricted scope.** A call is judged by the namespace it is for
  (`customer.attribution`) and by the namespaces of the text it carries that was read
  elsewhere (`endpoint_posture.carrying`). The reranks of memory, code and knowledge
  search, code search's pick, memory search's relevance judge, the code search's cause
  sentence and the tracker's duplicate check, its rerank and its judge, name each
  candidate's namespace: for the tracker, the tracker read, which a code namespace's
  binding or a fan-out makes another than the request's. `memory.ask`'s answer,
  premise and consistency calls name the namespace of each window row and of each
  knowledge passage, the bound code index for a code grounding row, and, under a deep
  pass, each row of the ranked pool it selects from. A knowledge synthesis names the
  namespace storing each chunk it reads, and a code answer each unit's namespace and the
  bound memory namespace its excerpts come from, and the tracker its history lines'
  records were read from. A code search over several namespaces or of a bound index
  (`memory.ask`'s code grounding) names the namespace searched for its rerank, pick and
  cause calls; memory search's rerank and relevance judge name each hit's namespace in the
  searched org, which a bound index makes another than the call's. `code.draft_doc`'s
  purpose call names the trunk whose index facts it sends, and the code link `revise`
  judge the code namespace whose code it sends. The retrieval judge names the namespace
  storing each excerpt it grades, and knowledge search's span narrowing the namespace
  storing each hit. An assistant answer's turns name the code namespace once a code
  read's result is among their messages, and each namespace whose stored text a tool's
  result holds, noted inside the tool call where the text goes into its answer or to a
  model (`endpoint_posture.watch_quotes`): the tracker a code search's history records
  were read from, the trackers a `search.query` tracker section read (those the caller
  may read, up to a cap, whatever namespace it addresses), the code namespace and the
  trackers a `memory.ask` record answer quotes, the namespaces of a code read's lessons,
  and what the call's own model calls carried. A result holding records of a kind the
  call noted no namespace for (a code search's or a search's tracker records, a later
  search page's among them; a record answer's code items or tracker records, by its
  keys) counts as no single namespace, whatever else the call noted. An answer whose token
  reads mirrored sources (a namespace with them, asked under session protection) counts as
  carrying a mirror's text from its first turn: its tools serve those documents under the
  namespace. The stored text a search embeds beside its query is named too: the profile
  section of `search.query` names the namespace of each section it embeds, the caller's
  other namespaces under `all_mine` included; the tracker's vector leg names the tracker
  for an item's own text and for the items its catch-up embeds, and a search of a
  repository's linked trackers names the first one for the item text it searches the
  others by. `code.bisect_candidates` names for its rerank the bound tracker and each
  linked tracker whose pull requests its scan kept, and the bound tracker, when the caller
  sends no text, for the issue text it embeds. A mirrored hit or chunk is named by the
  mirror that stores it. The scope is restricted when one of those is a mirror, a
  namespace classified [restricted](#restricted-namespaces), or no single namespace: a
  call for the whole org may carry any of its namespaces' text, a mirror's included. A
  directory that cannot be read counts as restricted. A search's query embedding is the
  caller's own text, judged by the request's namespace. A call that names no org is the
  deployment's own (the startup probe, the recalibration pairs) and carries no tenant
  text.
- **Batched jobs.** A job batches rows into calls by whom a call is for
  (`customer.groups`). While an endpoint may hold a call (a model endpoint setting or a
  provider switch's rebuild target that names a plain-HTTP URL, or a host this process
  called plain HTTP or keyless in the last hour, neither loopback nor allowed), each
  namespace's rows go in calls of their own, so a restricted namespace holds its own rows
  and the org's other namespaces' go on. With none, an org's rows share calls. The
  settings name a switch's target only once it serves, so the rebuild reads its target's
  URL itself. A keyless https endpoint shows only once
  called, and stops showing after an hour with no keyless call and on a restart: the
  batches a job forms until its next call lists it again are held whole, for five
  minutes.
- **The rule.** A plain-HTTP or keyless call for a restricted scope goes only when its
  host is loopback (`localhost` or a loopback address literal, never resolved; a name
  under `localhost` is not, since a resolver may send it upstream) or
  `LOOM_MODEL_ENDPOINT_INSECURE_ALLOWED` lists the host with a reason. Otherwise nothing
  is sent: a request answers 503 `MODEL_ENDPOINT_INSECURE` (category `configuration`,
  never retried) naming the endpoint's setting and the allowance, and the host only to a
  platform admin; a background job leaves the scope's rows for five minutes with no
  attempt spent, as for any held model call; a reranker keeps its input order, a
  classifier the caller's type and the duplicate check's judge the fit's verdict (naming
  `dupcheck_judge_skipped` in `degraded`); a knowledge search serves its hits
  unnarrowed, naming `spans_unnarrowed` in `degraded`. `code.ask` answers from lexical
  evidence without its question's vector, naming `question_vector_dropped` in
  `degraded`, and without its synthesis names `synthesis_skipped` in `degraded` and
  serves the cited evidence as an abstain with reason `synthesis_unavailable`. Optional
  legs are left out as for any failure of their call, named in `degraded` too: a profile
  section's vector, the vector leg of a code search, which then answers from its lexical
  leg (`vector_leg_dropped`), the vector leg of `tracker.similar` and
  `tracker.duplicate_check` and its catch-up, and the report's vector rank in
  `code.bisect_candidates`. The other legs answer. A `memory.search` or
  `knowledge.search` whose query embedding is held answers the 503, as it answers a
  failed query embedding; in `search.query` that section is left out
  (`memory_leg_dropped`, `knowledge_leg_dropped`). A held query embedding names the
  vector leg `tracker_unavailable` in a tracker answer's `legs`, which makes a duplicate
  check's `epistemic` `degraded`; a held catch-up keeps the table's answer and is named
  `vector_fresh_dropped`. A namespace's own classifier off the gateway sends no key, so
  a restricted namespace's text reaches it only at a loopback or allowed host. A hold is
  logged once a minute per host and scope, with the host, org and namespace, never the
  URL's path or the text, and not at all under
  [private work](live-broker.md#private-work) or later in a
  [marked request](live-broker.md#marked-requests).
- **Health.** The `model_endpoint_insecure` problem
  ([monitoring](../operations/monitoring.md#v1health)) names each configured endpoint
  that is plain HTTP and each host this process called plain or keyless in the last
  hour, keyed calls to the same host notwithstanding: `warn` while restricted text is
  held from it, `info` with its reason once allowed. The identity token exchange
  (`LOOM_INFERENCE_TOKEN_URL`) carries no tenant text and is not checked.

The allowance is a JSON object of host to reason, such as
`{"models.example": "the lab model server on the private network"}`: a bare host (no
scheme, port or wildcard), a reason of 1 to 200 characters, at most 100 hosts. The empty
object, the default, allows nothing beyond loopback. It is a live setting: `loom settings
set model_endpoint_insecure_allowed '<json>'` or Deployment settings in the dashboard
stores it for every process and records who changed it from what to what, which `loom
settings history model_endpoint_insecure_allowed` lists. A value set in the environment
is a deployment change and has no such record. A host is not allowed by being an
inference gateway host: a gateway can be plain HTTP, and the allowance carries a reason.
The installer's local model preset writes an allowance for `host.docker.internal`, where
the container reaches the model server on the host.

Each process checks its own calls. During a rolling upgrade a process of the previous
release sends as before, so the rule holds once every process runs a release that has
it.

## Outbound screen

The outbound screen (`server/knowledge/app/outbound_screen.py`, its matcher in
`server/knowledge/domain/screen.py`) keeps what an org marked as not for a wider
audience out of an answer that reaches one. With `outbound_screen_enabled`, the
assistant runtime holds every text frame of an answer whose audience reaches past its
asker, screens the whole text with the searches and names it lists, every field of text
or names its citations show, their quotes included, the names its coverage shows, its
charts' titles, columns and values and its clarification's question and choices, and
sends the screened answer or none. An answer for the asker alone is not held.

- **Citations.** The screen reads every field of a citation but its addresses and those
  that hold no text a source or a person wrote: its kind and verdict, its dates, digests,
  counts and flags, and the fixed words Loom writes, such as why it is not verified
  (`server/assistant/app/answer_screen.py`). A field a citation gains is read unless it is
  listed there, and a unit test fails on a field that is neither text nor listed.

- **Addresses.** A citation's key, link and namespace are what a host links it by, and
  so are the links of the sources the coverage asks the reader to connect or an admin
  withheld, and the refs whose recheck failed. The terms and the email detector read
  them, but the phone and card detectors do not, since an id in a link is often a long
  run of digits. A citation whose address the screen masked is left out with its marker,
  and the answer's support is computed again over the citations it sends, so an answer
  whose one verified citation was left out is unsupported; a masked coverage address
  stays masked in place.
- **Numbers.** Every number the answer shows, such as a chart's values or a citation's
  page or offset, is read as its digits by the terms and the card detector, but not the
  phone detector, since a byte count, a row count, an offset or a timestamp is often a
  run of 10 to 13 digits.
- **Charts.** A chart the screen masked anything in is left out whole, since a partly
  masked chart would plot values its result does not hold, and `charts_dropped` lists it
  with the reason `screened` and its title as screened. The titles of the charts the
  answer left out for other reasons are screened as text.
- **Clarifications.** An answer that asks which reading is meant is left with no
  `clarification` when the screen masked anything in its question or choices, since a
  masked choice would ask a question nobody wrote; its text, the question and the
  numbered choices, is sent as screened.
- **Echoes.** `namespaces_read` and `audience` are not screened. A host compares them
  with what it asked for and does not show them, and a masked name would fail that
  check.
- **Detectors.** Email addresses and phone numbers in the shapes the sensitivity
  classifier reads, and payment card numbers that pass the Luhn check.
- **Terms.** An org admin's list (`content.screen_terms.set`), matched literally after
  case folding, at word boundaries only. A term starts and ends with a word character
  and holds no control character. The list is indexed by each term's first word, its
  terms sorted under it, so a word of the text that starts no term costs one lookup,
  and one that does is read on one word at a time only while a term starts with what
  was read, however many terms share the word. The matcher checks the screen's
  deadline at each such word, so a screen past `outbound_screen_timeout_ms` stops in
  its thread too.
- **Actions.** Each detector and each term redacts its span (`[removed: <kind>]`) or
  blocks the answer. Overlapping spans join, and `block` wins.
- **Classifier.** `outbound_screen_classifier_model` may read the text after the
  matchers and may only block. A failure or a reply that is not a clear verdict
  withholds the answer as `unavailable` (reason `classifier`), and so does a classifier
  set while `LOOM_LLM_PROVIDER=none` runs no server-side LLM (reason `llm_disabled`), for
  which `content.screen` answers 409 `LLM_DISABLED`, since no retry runs it. For an org
  whose admin switched its model calls off, the screen is refused 403
  `MODEL_CALLS_DISABLED` before the matchers run, whatever the text holds, as every model
  call for that org is, and counts as no screen failure.
- **Withholding.** A list that cannot be read or holds more than
  `outbound_screen_terms_max` terms, a screen past `outbound_screen_timeout_ms` and a
  text past `outbound_screen_max_chars` withhold the answer. A withheld answer's coverage
  counts `withheld.screen` and names nothing; nothing is sent unscreened.
  `content.screen` answers 503 `screen_unavailable` instead. Health shows each reason
  with what clears it (`outbound_screen_unavailable`), a single answer past
  `outbound_screen_max_chars` included, so that a limit set below what answers reach is
  seen.
- **Never quoted.** No screen answer names the term that matched, and no refusal, log
  line, metric or ledger row quotes a term or the screened text. A span names its place
  and kind, and a refused term its index. The ledger keeps the verdict, the span kinds
  with their counts and the revision. An answer's own facts on its row, such as how
  many searches it ran, its coverage's leg states and its
  [quality trail](assistant.md#quality-trail), are taken before the screen, so a withheld
  answer's row still counts what it searched and grades what the model wrote; its
  `out_outcome` is the answer as sent.

The list is one org's rows in `loom.content_screen_terms`. A replica keeps it and checks
it on every screen with one read of the rows' newest version and their count, so a set
through any replica applies to the next screen. Concurrent screens of an org whose list
changed share one read of it, which runs apart from their timeouts: a read that outlasts
`outbound_screen_timeout_ms` withholds the screens waiting on it, and the list it reads
serves the next screen. A replica keeps the lists of the orgs it screened most
recently, at most 200,000 terms across them. A set is refused 503 `rollout_incomplete`
until every live replica runs the table's migration, and refused 422
`screen_terms_over_limit` only when it grows the list past `outbound_screen_terms_max`.
Both term ops refuse 422 an org argument that names no one org (`-`, `*` or a name with
surrounding space), as the other org-wide admin ops do. The security canary's
`outbound_screen` check sends a synthetic address for `everyone` and expects a span.

## Outbound hosts

The outbound calls of a server process pass one check, `egress_check` in
`server/core/hosts.py`, against the outbound host allowlist:

- the shared clients of `server/clients/_http.py` and every client of its own a module
  builds (`new_client`, or `hosts.egress_client` in `server/core`) run it as their first
  request hook, so a refused model call carries no key, identity header or budget;
- `vet_host` runs it before any name lookup, so a refused name is never resolved. A
  pinned send (a webhook delivery, an issuer's keys, a namespace's classifier) connects to
  the address `vet_host` vetted, and its name was checked there. The repository jobs'
  egress proxy vets each host a sandboxed job connects to the same way. A PromQL live
  source's request connects to the address `registrations.pin` (in checklist items
  1 to 7, `checklist.reach`) vetted with `vet_host_addresses`, which runs `egress_check`
  with the org's [approved live source hosts](#approved-live-hosts) before the lookup, as
  `vet_host` does, and each caller that builds the request returns on a refused pin first;
- a repository job on a host without the sandbox runs as a plain process that no proxy
  sees: a git job's remote is checked before git starts, and so is the host of the
  [forward proxy](../operations/code-index-operations.md#git-through-a-forward-proxy) its
  git connects through when one is set. A network job that names no remote (a dependency
  download, a submodule update) cannot have its hosts checked, so `enforce` refuses it and
  `report` runs it unrecorded. A refused clone, fetch or tier job is its entry's failure,
  kind `egress`, with a fixed reason that names no host, and the pass goes on to the other
  entries;
- the object-store and analytics-export boto3 clients run it before each send, and the
  local model download and the cloud credential refresh before they connect. The
  download checks each redirect's host before it follows it: the model hub redirects a
  file to a file host on another domain;
- an absorb's pass checks the hosts of the source deployment's ClickHouse and Postgres,
  which a platform admin names in `instance.absorb`, before it opens either, and the
  operation refuses them in `enforce` before it queues the pass. It refuses an address
  that names more than one host or escapes a character in its host
  (`server.identity.domain.absorb_source`): the Postgres driver would open hosts of a list
  the gate never checked, or read `%2F` as a local socket.

This deployment's ClickHouse and Postgres, the SMTP relay, the telemetry exporter, DNS
lookups and the cloud SDKs' own credential providers connect to what the deployment
configures and are left to network rules outside the process. So is the repository code a
build runs without the sandbox: the sandbox is what confines it. So is the host a listed
remote redirects a git job to on a host without the sandbox: git follows a redirect of its
first request to another host, and the check was asked about the remote's host alone. So
is a forward proxy the process's environment names: the check is asked about each
request's destination, never about the proxy's host. The HTTP clients connect through
`HTTPS_PROXY`, `HTTP_PROXY` or `ALL_PROXY`, except one built with `trust_env=False`, which
uses none of them (`server/knowledge/app/mcp_worker_read.py`, `server/router/app.py`,
`server/insights/app/cell_admin_auth.py`); the Vertex AI credential refresh connects
through the same three (`server/llm/vertex_auth.py`); a client of another ClickHouse
connects through `HTTPS_PROXY` over TLS and `HTTP_PROXY` on a plain connection by name,
never through `ALL_PROXY`, and through none on a plain connection to a vetted address
(`server/core/remote_ch.py`); the local model download connects through `HTTPS_PROXY`, and
the boto3 clients through `HTTPS_PROXY`, or `HTTP_PROXY` for an `http` endpoint, neither
through `ALL_PROXY`. So is an address a resolver or a hosts file maps `localhost` to:
loopback is decided on the name or the literal, never on a resolved address (`localhost`
in any case, bracketed or with trailing dots, a literal in 127.0.0.0/8, `::1` and an
IPv4-mapped loopback address).

`tests/unit/test_outbound_clients.py` fails on a client built any way the list above
does not name.

ONNX Runtime, which runs a local embedding model, a local reranker and the extractor's
speech models, reports usage to its vendor over connections of its own on Linux and
macOS unless `ORT_DISABLE_TELEMETRY=1` is set before it loads. The `server` package and
the extractor's `loom_extractor.stt` package set it as they are imported, and every
file that loads the library imports one of the two, or sets the variable, above the
load. So in a Loom process the library starts no uploader, keeps no device identifier
and writes nothing under the home or the temporary directory;
`tests/unit/test_runtime_telemetry_off.py` checks the files and where the library is
loaded. The library's Windows build does not read the variable and carries no uploader:
it emits operating-system trace events, which Windows records while a trace session
collects them and, based on user consent, may send to the vendor.

`outbound_hosts_mode` decides what a call to an unlisted host does:

| Mode            | Unlisted host                                                                                                                                                                                                         |
| --------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `off` (default) | nothing is checked                                                                                                                                                                                                    |
| `report`        | logged, counted and recorded, then sent                                                                                                                                                                               |
| `enforce`       | logged, counted and recorded, and refused before any byte is sent: `EGRESS_REFUSED` (503, category `configuration`, never retried); a webhook or tracker host check answers the same sentence through its own refusal |

A call made under [private work](live-broker.md#private-work) or later in a [marked
request](live-broker.md#marked-requests) is sent or refused the same way, and leaves no
log line, count or row (below).

A host is listed when `outbound_hosts_allowlist` names it: an exact host
(`api.provider.example`), a suffix entry that covers a domain and its subdomains
(`.provider.example`), or a CIDR that covers address literals (`198.51.100.0/24`, never a
name). `*`, a bare top-level domain and an any-address range are refused at save, and so
is `enforce` with an empty list while `outbound_hosts_implicit` is true. While it is true,
its default, the host of every URL an endpoint setting holds is listed implicitly,
defaults included and in a `*_JSON` setting's base64 form too: the model, embedding and
rerank providers, the gateway's token endpoint, the extractors, the object store's
endpoint, the identity providers, the cell router, the repositories and the proxy their
git goes through, the coverage source and Langfuse (`ENDPOINT_SETTINGS` in
`server/settings/__init__.py`). So is every `LOOM_INFERENCE_GATEWAY_HOSTS` entry. With the
setting false none of these is listed ([the allowlist alone](#the-allowlist-alone)). A URL
in any other setting, such as a CORS origin, the dashboard redirect or
`LOOM_PUBLIC_BASE_URL`, lists nothing. `localhost` and a loopback address are never
checked; a name under `localhost` is, since a resolver may send it upstream.
`LOOM_MEMORY_WEBHOOK_PRIVATE_HOSTS`, `LOOM_MEMORY_CLASSIFY_PRIVATE_HOSTS` and
`LOOM_LIVE_PRIVATE_HOSTS` are not allowlists: a private host is listed as well before
`enforce` reaches it. A live source's host listed in `LOOM_LIVE_PRIVATE_HOSTS` may resolve
to a private or loopback address, never to a link-local, multicast, unspecified or
instance-metadata one.

A host that comes from a table and not a setting is not listed implicitly: a webhook
receiver, a tracker or query-history source, a live source until its spec is approved
([approved live hosts](#approved-live-hosts)), a namespace's classifier, an org's issuer, a
cell's address, a remote `code.repo.add` registered. Neither is a host no endpoint setting
names: the model hub a local embedding model or a `builtin:local` reranker downloads from
and the file host it redirects to; the object store's AWS host
(`<bucket>.s3.<region>.amazonaws.com`) while `document_s3_endpoint_url` is empty (with
the setting, a request goes to the endpoint's own host); the STS host the analytics
export's role assumption reaches; or the metadata or token service a cloud provider's
credential refresh reaches. Run `report` first and list what Health names. Health leaves
out every call made under [private work](live-broker.md#private-work) or later in a
[marked request](live-broker.md#marked-requests) (below), such as connecting an account,
a mirrored source's private sync pass, a connected source's native searches and the
marked reads of a namespace that holds an active mirrored source. Before `enforce`, also
check that every host such work reaches is listed, the sync pass's fetches and the calls
connecting an account makes included.

The adoption report's collector is also a host no setting names. Under `enforce` the
[adoption worker](../features/observability/telemetry.md#self-hosted-adoption) asks the
check for it before it builds a report: when the host is refused, the pass sends
nothing, records the status `egress_refused` and does not fail. A send refused after the
pass asked is recorded the same way and ends the pass: no further report is built or
sent.

Each call to an unlisted host counts in `loom.egress.refused{host, mode, component}` (the
first 50 hosts a process counts, by name, then `other`), and once a minute per host,
component and mode a process logs it and writes a row to `loom.agent_events`: org and
namespace `''`, kind `egress`, operation `egress.refused`, the host, component and mode
in `args`. The row names no tenant and holds no content, and no per-org read reaches it.
A call made under [private work](live-broker.md#private-work) or later in a [marked
request](live-broker.md#marked-requests) counts, logs and writes nothing, since none of
the three may depend on what a mirror or a person's account holds, so Health does not
list a host that only such calls reach. That holds for the document bucket's calls too,
whose own threads run each one with its caller's context (`object_store._submit`), and
for a Vertex AI credential refresh, which `asyncio.to_thread` runs the same way. A
`builtin:local` reranker's model download is the one checked send that runs outside its
caller's context: its load is shared by every caller and owned by none
(`local_rerank.LocalReranker`), so a download that a call under private work, or later in
a marked request, starts still counts, logs and writes the row for the model's host, which
the deployment configures and no mirror's content decides. The
reads across orgs that count ledger rows (`fleet.cost`, the deploy delta, the analytics
export's `usage`) leave kind `egress` out, and the `insights.query` readiness probe signs
its counts for a scope none of these rows sits in ([analyst
provisioning](assistant.md#provisioning)); an older release serving beside this one
during a rolling upgrade counts them, and its probe reads every kept row at each probe
interval ([rolling upgrades](rolling-upgrades.md), rule 491). The row is kept as long as
`LOOM_RETENTION_AGENT_EVENTS_DAYS` says, forever at its default of 0. `/v1/health` reads
the last hour's rows across replicas: the `egress_refused` problem counts the hosts, is
`warn` when a call was refused and `info` when every one was only reported, and names the
hosts and components only to a platform admin and `loom doctor`.
`loom settings history outbound_hosts_allowlist` names who changed the list.

`enforce` is refused at save (409 `PRECONDITION_FAILED`, reason `fleet_not_ready`) while a
live process runs a release without the check, which would keep sending to unlisted hosts
with no sign: the gate migration `274_egress_gate.sql` marks the first release with it,
and `machines.fleet_at` reads every live process. `report` and `off` save at any time.
`ops.capabilities` reports `egress`: `off` or `report`, and under `enforce` `pending`
until every live process runs the check, then `enforced`. `enforce` set in a process's
startup settings (the environment or the settings file), which the save-time gate cannot
see, raises the Health problem `egress_pending` while an older process serves. An older
release ignores the stored override, so a rollback below the gate turns the check off on
that process.

Each process judges the stored overrides beside its own settings when it reads them, so
a stored `enforce` is applied only by a process whose own listing and allowlist admit
it. [A stored mode a process leaves out](#a-stored-mode-a-process-leaves-out) says what
a process does where they do not, what shows it and how to keep out of it.

This check is the in-process layer. Network rules outside the process are a separate
layer, off by default: the chart's
[per-component egress rules](../operations/kubernetes.md#per-component-egress) list the
addresses a component's pods may reach, and an FQDN-aware egress proxy can match names.
They cover what the process does not check, such as ClickHouse and Postgres connections.

### The allowlist alone

`outbound_hosts_implicit` is true by default. Set to false, under `report` and `enforce`
a host is listed only when `outbound_hosts_allowlist` names it; `localhost` and a
loopback address stay unchecked. None of these is listed without an entry of its own:

- the host of an endpoint setting's URL (`ENDPOINT_SETTINGS`), a default's included: the
  model, embedding and rerank endpoints, the gateway's token endpoint, the document
  extractors and the object store's endpoint, the OIDC issuer and the end-user issuers,
  the cell router and its upstreams, the operator's repository remotes and the proxy
  their git goes through, the coverage source and Langfuse;
- a `LOOM_INFERENCE_GATEWAY_HOSTS` entry;
- an approved live source's host ([approved live hosts](#approved-live-hosts)): an
  approval adds none, `live.source.set_spec` answers an empty `hosts_added`, and an
  approved source's hosts are reached only when the allowlist names them. Every process
  still reads and keeps the hosts of a source approved meanwhile, so setting the listing
  back to true lists them for the source's org at once, though no `hosts_added` answer
  showed them: read each namespace's live sources (`live.source.list`) before turning
  it on.

`enforce` then loads with an empty allowlist, and refuses every send the check covers
but one to loopback. What the check does not cover (above) is the same as with the
listing on: ClickHouse, Postgres, the SMTP relay, the telemetry exporter, DNS lookups,
the cloud SDKs' own credential providers, repository code built without the sandbox,
the host a listed remote redirects a git job to on a host without the sandbox, a
forward proxy the environment names, and an address a resolver or a hosts file maps
`localhost` to.

On a deployment that calls other hosts, turn the listing off in this order: set
`outbound_hosts_implicit` to false under `report`, where every call is still sent; read
the hosts of `loom.egress.refused{host, mode, component}`, or of the log lines each
process writes for them (above), over a period that covers the deployment's work, since
Health names only the newest five; add each expected one to `outbound_hosts_allowlist`;
then set `enforce`. `outbound_hosts_implicit` goes back to true, by a save or a reset,
only while the settings then in force hold: with `enforce` and an empty allowlist it is
refused (422), so add an entry or leave `enforce` first.

A stored override applies once a process has read the stored overrides, which it does
while it starts: a send made before that, such as the fetch of a missing local model
file, goes by the process's startup settings. A run that must send nothing sets both
`LOOM_OUTBOUND_HOSTS_MODE=enforce` and `LOOM_OUTBOUND_HOSTS_IMPLICIT=false` in its
environment, or `outbound_hosts_mode` and `outbound_hosts_implicit` in its settings
file. A start whose model file is missing, and whose fetch is refused or fails, logs one
line that names the directory to copy in and
[run with no network](../operations/run-with-no-network.md), which gives that setup.

Saving false is refused (409 `PRECONDITION_FAILED`, reason `fleet_not_ready`) while a
live process runs a release that does not read the setting, which would keep listing the
endpoint hosts: the gate migration `322_egress_implicit_gate.sql` marks the first
release that reads it. True and a reset pass that gate at any time. Saving `enforce`
waits for the same migration, and not for the check's own, while the listing is off:
stored, which the process that takes the save reads again before it answers, so a
listing another replica stored off counts at once, or off in that process's startup
settings. Beside it an older process would enforce with the endpoint hosts still listed.
So does a save or a reset of the mode, the allowlist or the listing that leaves
`enforce` in force with no allowlist entry, whichever of the three it names: the
allowlist emptied under `enforce` is refused as `enforce` saved beside an empty
allowlist is, since an older process leaves a stored `enforce` out beside an empty
allowlist (below). A reset is judged on the value the process that takes it started
with, and a save of the allowlist that keeps an entry is not held. Under `enforce` with
the listing off, `ops.capabilities` reports `egress: pending` until every live process
reads the setting, and false set in the startup settings of some processes only, which
no save passes through, raises `egress_pending` while an older process serves
([rolling upgrades](rolling-upgrades.md), rule 599).

`enforce` with an empty allowlist holds only on a process whose listing is off: one
whose listing is on leaves a stored `enforce` out
([a stored mode a process leaves out](#a-stored-mode-a-process-leaves-out)).

A process of a release before the gate migration, such as one rolled back to it, does
not know the setting. Beside a stored `enforce` and an allowlist with an entry it
enforces with the endpoint hosts and the approved live hosts listed again; beside an
empty allowlist it ignores the stored `enforce` and checks no host, unless its own
startup settings set a mode. So before a rollback to such a release, store an allowlist
entry or reset `outbound_hosts_mode` ([upgrades](../operations/upgrades.md)).

### A stored mode a process leaves out

A stored `enforce` is applied only by a process whose own listing and allowlist admit
it: the allowlist in force there names a host, or `outbound_hosts_implicit` in force
there is false. A process started with the listing on and no allowlist, where neither
is stored, leaves the stored `enforce` out and refuses no host: it goes on in the mode
it started with, `off`, which checks none, unless its startup settings set `report`. It
logs that once and reports `egress_mode_ignored`:

- `/v1/health` answered by that process raises `egress_mode_ignored` (`warn`) for as
  long as it lasts, with the rule only to a platform admin;
- `loom doctor` raises it with the rule when it reads the stored overrides and they do
  not hold beside the settings it loads;
- a workers process answers no `/v1/health`: its signs are the log line and, with
  metrics exported, its `loom.health.problems{code="egress_mode_ignored"}` series (1
  while open).

No other process shows it: a replica where the stored `enforce` holds answers
`egress: enforced` and raises nothing.

A save or a reset is judged with the settings in force in the process that takes it, a
server or the `loom settings` command, its startup settings included, and each process
judges the stored values again beside its own. So a stored `enforce` gets there by:

- a save of `enforce` where startup settings differ in the listing or the allowlist:
  saved, by the API or by `loom settings set`, through a process started with an
  allowlist (`LOOM_OUTBOUND_HOSTS_ALLOWLIST`) or with the listing off
  (`LOOM_OUTBOUND_HOSTS_IMPLICIT=false`, or the same keys in its settings file), it
  holds there and on every process started the same way, and is left out by one started
  with the listing on and no allowlist;
- a later save or reset of the allowlist or the listing through a process whose startup
  settings admit what it leaves. With `enforce` and the listing off stored and no
  allowlist, `loom settings reset outbound_hosts_implicit` from a command started with
  `LOOM_OUTBOUND_HOSTS_ALLOWLIST` holds there, and every server started with the listing
  on and no allowlist then leaves `enforce` out. With `enforce` and an allowlist entry
  stored, the allowlist saved empty through a process started with the listing off holds
  there, and every process started with the listing on then leaves `enforce` out. That
  second change is refused (409 `fleet_not_ready`) while a live process runs a release
  before the listing's gate migration, which leaves `enforce` out whichever listing it
  started with ([the allowlist alone](#the-allowlist-alone)); once every process runs
  this release nothing refuses either. One process is the exception in both: started
  with `enforce` and an allowlist entry of its own, on this release with the listing on
  or on the older one, it leaves the stored empty allowlist out instead and keeps
  enforcing;
- two saves made in the same instant through two replicas, each judged against the state
  before both, since the table has no conditional write: a reset of
  `outbound_hosts_implicit`, or of the allowlist, beside a save of `enforce` leaves
  `enforce` stored alone, and every process whose startup settings do not admit it
  leaves it out.

To keep out of it, give every process the same outbound startup settings
(`outbound_hosts_mode`, `outbound_hosts_allowlist` and `outbound_hosts_implicit`), the
environment a `loom settings` command runs in included. Storing the listing and the
allowlist with the mode gives every process the same three values, since every process
reads a stored value, but only until one of them is next saved or reset: that change is
judged where it lands, so make it through a process whose outbound startup settings are
the servers'.

### Approved live hosts

A live source's host and replica hosts are listed for its org's live calls once its spec
is approved and its golden check passed on the target it names now, with no change to
`outbound_hosts_allowlist`, which stays the operator's. Only the vetting of a live
source's host (`registrations.vet`, which the source's checks and every connection to it
run) asks the check with the source's org, so another org's live calls, a webhook, a
tracker, a model call and every other client still need the host on the allowlist. The
allowlist alone does not bound that org's live calls: removing a host from
`outbound_hosts_allowlist` leaves an approved live source on it reachable for them, and
removing the source, or moving it to another target, cuts them off. All of this holds
while `outbound_hosts_implicit` is true. With it false an approval lists nothing, a
source's hosts are reached only through `outbound_hosts_allowlist`, and no process
waits for the read below ([the allowlist alone](#the-allowlist-alone)).

Every server and workers process reads these hosts before it serves or runs a pass and
every 30 seconds after (`server/live/app/egress_hosts.py`), and an approval lists its
source's hosts on the process that made it at once. Another process lists a newly approved
host within 30 seconds, and a removed or moved source's hosts leave at its next read.
Until the first read succeeds none of them is listed, and a failed read keeps the hosts of
the last one. A process whose first read failed tries again 30 seconds later; under
`enforce` it refuses these hosts until a read succeeds, and runs no re-check of a live
source meanwhile (`live.source.check` answers `BACKEND_UNAVAILABLE`, the worker's pass
checks nothing), so no source's stored state turns refused for a host the process has not
read yet.

The golden check an approval runs vets every host the approval lists before it connects,
the replica hosts it never connects to among them, and fails the host item when one is
refused.
Under `enforce` the check refuses a host it does not list, so an approval adds no host
while enforce is on: a platform admin lists a new source's hosts first, with `loom settings
set outbound_hosts_allowlist` or on Deployment settings (search outbound_hosts_allowlist),
as that refusal says. A source approved before `enforce` was turned on keeps its hosts
listed for its org.

`live.source.set_spec` answers `hosts_added`: the source's hosts the check does not list
for its org's live calls yet, which approving the digest adds. It is read for each answer
and never stored, and it is empty under `enforce`, where the approval refuses such a host
instead of adding it, and with `outbound_hosts_implicit` false, where an approval adds
none. The hosts of a source approved while the listing is off are still read by every
process, so they are listed for its org once the listing is on, shown by no `hosts_added`
answer.

## Outbound webhooks

Task inbox webhooks and memory webhooks share one sender (`server/core/webhooks.py`).

- **No value leaves.** A memory webhook event carries the event type, ids, the memory key,
  the version, the identity tuple, the actor, the request id and a timestamp, never a
  value, tags or evidence (`server/memory/domain/webhook_events.py`); a task notice
  carries ids and kinds, never task text. The receiver reads the value with its own
  token, so authorization of the content stays at read time. The key is sent to every
  registered receiver, including one whose token may not read the row, so writers keep
  secrets and facts out of keys.
- **Signed.** HMAC-SHA256 over `"{id}.{timestamp}.{body}"` in the Standard Webhooks
  headers; the timestamp lets a receiver refuse a replay. The secret is an environment
  variable a registration names, never stored; only a name under the registering org's
  own prefix (`webhook_secret_ref_ok`) is read, so no tenant can have Loom sign with
  another's secret. The secret is the org's by design, not one webhook's: two webhooks
  of the org that name it sign alike, so a receiver checks `org` and `namespace` in the
  signed body.
- **No request forgery inward.** Each delivery resolves the host, refuses loopback,
  private, link-local and multicast addresses (`server/core/hosts.py`), connects to the
  address it vetted and follows no redirect. A host a caller names is looked up on the
  event loop (A then AAAA, from `/etc/resolv.conf`, read again when it changes; not
  `/etc/hosts` or nsswitch, and no search domains), so a deadline ends the lookup and
  nothing of it outlives the call; a host an operator allowlisted is looked up by the
  system resolver. Memory webhooks also refuse plain `http`
  and refuse an inward URL at registration; `LOOM_MEMORY_WEBHOOK_ALLOW_HTTP` and
  `LOOM_MEMORY_WEBHOOK_PRIVATE_HOSTS` are the operator's exceptions. A refusal does not
  name the address, a URL with a user name or password is refused, and logs name the
  host only.
- **A namespace's classifier is held to the same rule.** Off the inference gateway, a
  `classify_endpoint` must be https (`namespace.register` refuses another with 422), and
  `memory.set(classify=true)` posts only to the public address its host was vetted to,
  with no redirect and no gateway identity headers. On every path, `namespace.register`
  also refuses a URL with a user name or password, a control or whitespace character, a
  host httpx and `urlsplit` read apart, or a host that is not a bare name or address
  literal (a zone id, a percent-encoded name). A URL at a listed gateway host is held to
  the gateway's rule, https at the default port, also while the gateway is not required:
  another port of that host is inward reach. A host `LOOM_MEMORY_CLASSIFY_PRIVATE_HOSTS`
  names is the operator's exception, reachable on any port and path, so it lists only a
  host that serves nothing else. A failed call is reported in `degraded` by its kind
  alone, so the write's answer cannot map which addresses and ports answer. Its name
  is looked up on the event loop, as a delivery's is, so the call's deadline ends the
  lookup: however many namespaces aim at names that never answer, nothing of their
  lookups outlives their calls, and no namespace holds a resource another one's
  classifier needs.
- **No slow receiver holds a worker.** One deadline per POST covers the name lookup, the
  connection and the status line (`LOOM_MEMORY_WEBHOOK_ACK_TIMEOUT_SECONDS` for memory
  webhooks, a fixed 10 s for task inbox notices), and the answer's body is never read.
- **No network on the request path.** A memory write leaves outbox rows; a worker sends
  them. The outbox holds keys and user ids, so erasure clears it.

## Secrets

- **Dev signing secret.** A deployment (`LOOM_DEPLOYMENT=1`) that requires auth refuses
  to start with the checked-in dev secret; only `LOOM_INSTANCE_LABEL=deploy:dev` is exempt
  (`require_real_signing_secret`). `loom doctor` and `/v1/health` flag it elsewhere
  (`dev_jwt_secret`).
- **Stored tokens.** Private-repository tokens, tracker-source passwords, document-source
  credentials (`loom.knowledge_sources.credential_enc` and `secret_enc`), provider keys,
  the signing keys in `loom.signing_keys` and the audit key are sealed at rest under the
  sealing root, with a Fernet key derived from the root and a per-purpose salt (`seal` and
  `unseal` in `server/core/secrets_at_rest.py`), so one purpose's value never opens as
  another's. The roots are in [the sealing root](#the-sealing-root) below. A value no root
  opens is entered again where an operation takes one (a repository entry is removed and
  added again). A removed repository's `loom.code_repos` row keeps no token:
  `code.repo.remove` writes it empty. A removed tracker source's `loom.qa_sources` row
  keeps no password: `tracker.source.remove` writes it empty. A mapping or an audience
  change (`tracker.source.set_mapping`, `tracker.source.set_audience`) writes the sealed
  password its row held, sealed again under the sealing root when another root opens
  it. One that no root opens stays in the row as it is, through an audience change too,
  and opens again under the root that sealed it. While it does not open, Loom builds no
  client for the source and closes the one a process holds at its next read: its
  namespaces answer as unavailable, and `tracker.source.inspect` by name,
  `tracker.source.check` and `tracker.source.set_mapping` answer `CREDENTIAL_REFUSED`
  before the source is asked.
  `tracker.source.rotate` enters the credential again. Every op that writes a source's row
  holds the source's claim and writes two versions or more past the newest stored; a
  change of a registered source carries the row as read under the claim: a row holds the
  credential of the newest rotation, and a change that began before a removal ended writes
  nothing, whether the name is then free (`NOT_A_SOURCE`) or registered again (503
  `GRANT_BUSY`). A registration is told from the next by its `created_at`, in whole
  seconds: a name removed and registered again within the second it was first registered
  reads as the same registration, and a change in flight is refused there only when the
  namespaces differ or, for a mapping change or a rotation, the endpoint, credential or
  mapping. `loom secrets reseal` takes no claim: it writes its copy of a row one version
  past the one it read, so a change written meanwhile stays the newer row. A mapping
  change or a rotation whose probe ran before another change replaced the source's
  endpoint, credential or mapping answers 503 `GRANT_BUSY` and stores nothing, so no
  credential and mapping are stored together that no probe read through
  ([adding a tracker source](../features/tracker/record-contract.md#adding-a-tracker-source)).
  A sign-in session's refresh
  token from the identity provider is sealed the same way. When it does not open, the
  session is refused at its next refresh and its owner signs in again, whether single
  sign-on is on or off, and a sign-in in flight starts again.
- **Ledger arguments.** `loom.agent_events` stores free-text arguments as
  `sha256:<digest>/<length>`, not text (`server/observability/event_args.py`). The digest
  of a call's arguments (`args['_sha256']`) and every entry of the map are built without
  the fields the op marks as carrying a credential, without every argument that an op which
  takes a credential does not declare, and without an undeclared argument whose name marks
  a credential, so they are the same whatever such an argument holds. The digest is unkeyed
  and names no org or namespace, so the same rule leaves out every field an op marks
  `LEDGER_HIDDEN`, and every argument such an op does not declare: the addresses of a
  `grants.resolve` call, the person and the address of `person.alias_add` and
  `person.alias_remove`, the requester of `knowledge.source.remove` and
  `knowledge.source.exclude`, the rules of `knowledge.source.set_rules`, the cases of
  `knowledge.suites.publish` and `knowledge.suites.add_draft`, the `crawl_options` of
  `knowledge.source.add` and `knowledge.source.update`, the `preview_sha256` of
  `grants.create`, and the `alias_id` of `person.alias_confirm`. The op's audit row holds an address or a text of such a field
  only as a hash keyed by the root secret (a principal requester, `user:<id>`, it names in
  clear, as it names its actor). An alias's id is an unkeyed hash of the org, the person
  and the address (`alias_rows.alias_id`). The audit rows of the alias's add and removal
  hold that address only keyed, so the ledger leaves the id out as it does the address,
  and the proof's audit row holds nothing of either. The ledger row has other readers and
  a longer life than the records that hold the value: a namespace admin reads the row
  through `erasure.export` but cannot read a crawl source's selectors, and an erasure
  keeps the row's `_sha256` after a suite's cases are gone. A reader of the row tests no
  guess of such a value against it. A field an op marks `LedgerWithheld`
  holds text that a secret's screen stores masked or the `high` tier keeps from a reader
  ([Sensitivity](#sensitivity)). Where its mark withholds the text sent there, the map and
  the digest leave the field out and keep only its length, under `_withheld`, and the row
  keeps no `out_extract_prompt_keys`, the hashes of prompts that hold the text. A
  document's text, title, description and bytes; every text of a call whose handler writes
  a memory row or a decision record (a point write's value and `relations`, an update's, a
  lock's, an expiry's or an apply's reason, a link's label, explanation and evidence, a
  promotion's rationale, an observation's tool input and output, a profile section, a
  procedure, a run's report and grade, a curated import, a reviewer's rewrite, an answer
  to a question, the text of a decision, hypothesis, requirement or experiment record, and
  a review's reason and note), but an amend's reason, which its audit row keeps as sent
  and no row holds, and a redaction's reason and redactor, which `memory.history` serves
  as written; a revision's, a batch's, a merge's or a restore's value; a run's
  requirements, what its progress reports it doing, its last action, checks and commits,
  and a declared intent's summary, which the run stores masked; a question's texts, which
  its inbox stores masked; and the text and reason of a change an agent asks a person for,
  which a request refuses for a `high` memory, are withheld always: the screen reads the
  source's settings, the blacklist that empties a run's text the namespace's patterns, a
  write that restates a held row (a refused one included) and a revision keep the stored
  row's tier, a change request reads the memory's, and a record's tier reads a statement
  the server composes, none of which the call tells.
  `tests/unit/test_ledger_withheld_text.py` holds each place of the input, a field of a
  record the input holds included, of an op whose handler reaches `handle_memory_set`,
  `handle_decision_record`, a memory row's builder or insert, a redaction that rewrites a
  stored version, or the Postgres commit of a revision to a mark, or to a reason, under
  the op, that it holds no such text (a key, an id, a tag, a path); it does not follow a
  read that waits for the publication pump or scores a document in memory, which writes
  nothing the call sent. A conversation's text, a capture's messages, a correction's
  reason and external sources, and a set-aside note are withheld when they read as high, a
  label in one message and its value in the next included. The mark decides from the call
  alone, so the policy gate, a `policy.check` dry run and the stored row agree; it reads
  at most 4 KiB of a text on the event loop, withholds a longer one unread, and withholds
  a text its check fails on. An argument named for a SHA-256 (`if_match_sha256`,
  `approved_sha256`), at any depth, is left out of every call: it holds the hash the
  server answered of a stored text. Of an answer, only `skill.get`'s row keeps
  `content_sha256`, which its fetch count reads; on the row of a `memory.get` or a write
  it would be the hash of a value a viewer may not read. A reader of such a row, a viewer
  below the tier included, confirms no guess of the withheld text from it; a row an
  earlier build wrote keeps its digest until the ledger's retention. An `outcome` is kept
  as a word only where the op declares a fixed set of them, and as a digest only where it
  is a text. A call left with no argument to digest has no `_sha256`. The identity keys
  are columns of the row, never part of the map. A key the transports read or the mark of
  a restricted namespace stays, whether the op declares it or not, with text, a number, a
  switch or nothing (the mark as the server writes it), and is left out with an object or
  a list. The row of a `policy.check` call reads the call it judges the same way, an
  identity key of that call under the same rule, without those keys and the identity keys
  where the judged op does not declare them, and keeps no other argument that
  `policy.check` does not declare, nor an `operation` that names no op. The `error` entry
  of a call its input model refused names the field and the rule it broke.
- **Errors.** A 500 carries only the request id, never exception text.
- **Repository.** `make lint` runs `scripts/gates/check_no_secrets.py` over tracked files.
  It catches prefixed provider keys and tokens, private-key blocks, chat tokens with a 24+
  character tail, and the URL and command-line shapes of [Sensitivity](#sensitivity). It
  gates on a value's shape, not on an allowlist of known fake strings: a URL or
  command-line value counts only when it looks like a password, once percent-decoded 8 to
  512 characters holding a letter and a digit, with no template marker (`{`, `}`, `$`,
  `<`, `>`, a `%` that is not an encoded byte, `***`, `xxxx`) and no placeholder word
  (`example`, `test`, `changeme`). A test that needs such a URL writes it in parts. A
  finding names the file, the line and the kind, never any part of the value. The server
  detector, the CLI and SDK redactors (`redact_secrets`, `redactSecrets`) and the
  coding-agent plugins' `redactSecrets` are tested on the same cases,
  `sdk/testdata/secret_vectors.json`; a case marked `looks_like` is a shape the gate
  passes on purpose.
- **TypeScript SDK credentials.** When a token provider sets an `origin` (`MachineLogin`
  always does), `Transport.providerBearer` (`sdk/typescript/src/transport.ts`) refuses its
  token for a request to another origin, before reading the token. The constructor drops an
  `Authorization` header of any letter case from `TransportOptions.headers`. `redactHeaders`
  (`sdk/typescript/src/logging.ts`) prepares every logged header value. `toJSON` shows the
  credential only as `apiKeyHint`, and the key lives in a private field that `inspect` does
  not show. These hold for `post` in the
  [transport property tests](../development/testing.md#sdk-transport-properties). The headers
  of `TransportOptions.headers` live in a private field beside the key, and `redactHeaders`
  is called only for a line that is written.

### The sealing root

A stored value is sealed under the sealing root, `LOOM_SEALING_SECRET` or the root an
external key manager unwraps from `LOOM_SEALING_KMS_KEY`, and opens under it or under the
root it replaced, `LOOM_SEALING_SECRET_PREVIOUS`, while a reseal moves values off that
one. The signing root, `LOOM_JWT_SECRET`, opens no stored value, so a leaked signing root
opens none, and replacing it leaves every stored value opening. With no sealing root
nothing sealed is stored, and a server with auth on does not start. With auth off a write
that would seal a value answers 422 `NO_ROOT_SECRET`: a credential, the model settings, a
document whose screening holds a span. The insights analyst's secrets are not drawn, so
insights queries are unavailable. A handle a caller holds and hands back (a sign-in
cookie, a page cursor, a signup link) is no stored value: it is sealed under the signing
root alone (`seal_handle`, `open_sealed`), so it never waits for the key manager and opens
on every replica while they roll a sealing root, and with no signing root none is sealed or
opened. With auth off a token grants nothing a tokenless call lacks, so the two roots may
be equal: Loom Lite passes its directory's signing root as the sealing root when none is
set, and `make bootstrap` and `loom up` set an auth-off `.env`'s signing root as its
sealing root when the `.env` predates one.

- **Key manager.** `LOOM_SEALING_KMS_COMMAND` is a JSON array, the argv of a command that
  reads the wrapped `LOOM_SEALING_KMS_KEY` on stdin and writes the root (at least 32
  bytes) on stdout. Each process runs it once at boot, a `loom` command before it opens
  the saved model configuration, with a 30 s timeout, and after a failure again on a
  backoff of 30 s up to 10 minutes, one run at a time; its output is never logged, and it
  runs without the process's `LOOM_*` variables and model provider keys. While it has not
  answered, every seal or unseal that needs the root answers 503 `BACKEND_UNAVAILABLE`
  (`reason: "sealing_unavailable"`), a document source's turn ends
  `credential_unavailable`, and `/v1/health` raises `sealing_root` (error). Tokens and
  every other read keep serving. A process that starts meanwhile serves: a saved model
  configuration sealed under the root holds model work (503, retried) until it opens; the
  signing keyring, the tracker sources and the repositories load the values under it
  unopened. A write that would carry such a value forward (a tracker source's audience
  or mapping, a repository's new branch) and a read or probe of such a tracker source
  answer 503, which the source's breaker does not count. No clone, fetch or forge read of
  such a repository runs: the PR history pass skips it with a note, and a `loom code`
  command that would clone, fetch or read its forge exits 2. An RS256 signing
  key whose private half waits for the root verifies from its public half; a token of an
  HS256 key answers 503 `AUTH_UNAVAILABLE` with `Retry-After: 30`. Each is read again
  once the key manager answers. An SSO sign-in that keeps the identity provider's refresh
  token answers 503 before it exchanges the provider's code, and so do a session's and a
  connected account's refresh before the provider rotates theirs; a sign-in that meets
  the outage after the exchange revokes the token at the provider. A value is never
  sealed under the signing root instead.
- **Readiness.** The `sealing_root` check is a startup gate. It refuses both
  `LOOM_SEALING_SECRET` and `LOOM_SEALING_KMS_KEY` set, a key without its command, a
  `LOOM_SEALING_SECRET` shorter than 32 bytes, and, with auth on, no sealing root or a
  sealing root, current or previous, equal to `LOOM_JWT_SECRET`.
  `LOOM_SEALING_SECRET_PREVIOUS` beside the current root opens and never seals, which is
  how a new root reaches every replica before any replica seals under it
  ([deployment](../operations/deployment.md#identity-and-authentication)). A root the key
  manager unwraps after the gate passed and that equals the signing root is refused too,
  and `/v1/health` raises `sealing_root` (error) naming the clash.
- **Reseal.** `loom secrets reseal` seals again under the sealing root every stored value
  `LOOM_SEALING_SECRET_PREVIOUS` opens, keeping each value's creation time. A row its scan
  reads under the sealing root takes no lease and is not read again, so a reseal with
  nothing to move, such as the chart's hook on an upgrade that changes no root, reads each
  registry once. `--check` exits 1 while a value, or a sign-in in flight, opens only under
  the previous root, or a value opens under neither root, which a mistyped previous root
  makes of every value under the replaced one: whether the previous root may be removed.
  `--check-open` exits 1 while a stored value opens under neither sealing root and 2
  whenever it could not run, under the Postgres authority while the upgrade's copy of a
  table it reads there has not passed among them, writing nothing; an upgrade from the
  release that still opened values under the signing root runs it first
  ([upgrades](../operations/upgrades.md)). An upgrade runs it on the stores the previous
  release left, so it registers no participant and opens no saved model configuration:
  one that does not open is named with the other values. Under the Postgres authority the
  sessions' refresh grants are not resealed: a session's next refresh writes its grant
  under the sealing root, and the others lapse 30 days after their token was issued.
  `--check` counts those under the previous root, and `--check-open` names those under
  none. Exit 2 is a refusal to start (a missing root, a sealing configuration readiness
  refuses, the key manager), also when the saved model configuration a reseal or `--check`
  opens first waits for the key manager, and exit 3 a pending model change; nothing was
  written in either.
  A tracker feed's token is in its team's record database, which neither the reseal nor
  `loom doctor` reads: each of these says so in one line, and a `loom tracker-feed sync`
  of the repository seals it again.
- **Health and doctor.** `/v1/health` raises `sealing_root` (error) on a sealing
  configuration the process refuses, auth on with no root among them, and while the key
  manager has not answered. `loom doctor`'s `sealing_root` line fails on a refused
  configuration or a key manager that did not answer, warns while no root is set (auth
  off) or values remain under the previous root (it counts them by root) or under none
  (to enter again), and passes otherwise. A value no root opens counts
  `loom.secrets.unseal_failed{purpose}`.

### Audit key

The deployment's audit key is an Ed25519 key in `loom.audit_keys` (Postgres's table of
the same name under its authority) that signs audit notes in the signed-note format: the
text, a blank line, then one `— loom.audit <base64(key hash, signature)>` line per signer,
the key hash being the first 4 bytes of SHA-256 over `loom.audit`, a newline, the byte
0x01 and the public key (`server/core/audit_keys.py`). So a note verifies with the public
key alone, and `verify_note` answers True only when at least one line is by a given key
and every such line verifies: an unsigned or stripped note is False. The private part is
sealed (purpose `audit_key`) and moves with every reseal, which deletes the key's earlier
versions; the public part is in the clear. The credential upkeep worker makes the first
key, and `loom secrets rotate --audit-key` makes the next, which signs from two keyring
refresh intervals on, so every process reads it before any note carries it. A compromised
sealing root needs this rotation too. A retired key keeps its private part for a day, so
it can co-sign the note that records its rotation, then the worker blanks it, unless the
[governance journal](governance-journal.md#the-drainer) still signs under it or could not
be read; its public part stays, so every earlier note still verifies. `credentials.list`
lists the key not retired (kind `audit_key`, owned by the deployment), the active one or,
after a rotation, the one waiting to sign, without its private part; a retired key is not
listed.

With a governance journal store, the key history a note is checked against is the
journal's genesis and rotation records, which a write to `loom.audit_keys` cannot change,
and a key signs only once that history lists it (`server/insights/app/audit_signing.py`,
through which every audit note is signed and checked): the checkpoint leg seals unsigned,
and an evidence pack export is refused with 503 `evidence_unavailable`, until the drainer
has recorded a new key's rotation. A key rotated for compromise is trusted for the journal
records up to its `compromised_after` seq, so `loom compliance verify-chain --journal`
reports a checkpoint it signed past that seq as a `signature` break, which covers no
unsigned window, and the key signs nothing again, not even after a restore of
`loom.audit_keys` to before its rotation. It takes a window sealed again as restored only
after a `restore.reconciled` record whose note the same history verifies, so a writer of
the governance outbox cannot excuse a checkpoint row it deleted or rewrote.

### Credential inventory

Every column holding a sealed value is one entry of `server/core/sealed_columns.py`:
`STORED` for ClickHouse and `STORED_PG` for Postgres under its authority. `loom secrets
reseal` walks the registry, and a removed repository's or tracker source's row
(`clear_retired`) is written empty there, whichever root opens it. One under the current
seal root or none is counted apart, as a removed row to clear, and `--check` fails only on
one another root opens; `--check-open` and the doctor do not count it. Each entry that holds a credential names its kind and its owning
scope: a namespace, the org, or the deployment. An entry's `in_force` filter (a signing
key not retired, the committed model configuration) names the rows whose value serves
now: the inventory and its hourly count read those alone, and the reseal reads every row.

`credentials.list` ([Credential inventory](../features/credentials.md)) reads each entry
keyset-paged by its key, beside the sources synced through a sync-worker profile, the
read-service connections, the bot keys, the delegations (read through
`server.auth.consent` with the caller's view, as `delegation.list` reads them) and the
tracker sources. A row is listed to the admins of its owning scope and of each namespace
one of its uses names, cut to the reader's view (`server/identity/domain/credentials.py`):
the deployment's to platform admins, the org's to its admins and platform admins, a
namespace's to the admins whose view holds it. A bot key never reaches a namespace admin,
and its rows are not read for one; a delegation reaches only an admin whose view holds one
of its namespaces. A call that names `holders` reads only those holders' rows, by each
entry's namespace and name columns, and no row source whose rows name no holder. A row the
view leaves out is not counted, does not shorten a page and never names a cursor, and a
view that cannot be told, or that a failed read cut, lists no namespace-owned row or
delegation and shows no use. The store selects a value's first 12 characters, whose
creation time dates it, and the value itself only to tell which root verifies it
(`sealed_root`, which decrypts nothing, once the row is shown); neither leaves the
handler. Each kind's removal is in the feature page's table, and the line on uses is the
same bytes in every view.

## Security canary

With `security_canary_enabled` on and `security_canary_org` set, one round per
`security_canary_interval_s` sends requests the deployment must refuse to its own
`public_base_url`, the address its clients use, so a proxy, a load balancer or a replica
on another build answers as it answers them. One round runs at a time in the deployment,
under a lease; the `security_canary` worker starts it, and `loom doctor --security` (the
platform admin route `/v1/admin/security_canary.run`) starts one or attaches to the one
running. Only a server that takes `security_canary_org`'s work runs a round, reads one or
removes the canary, as a worker pass takes an org's work; on a cell that does not, the
routes answer 409 `PRECONDITION_FAILED` with reason `canary_org_elsewhere`. Where another
cell takes the org's work, Health on this cell reads the canary as off, since that cell's
servers run and report its rounds; where no server takes the org's work (it is suspended,
deleted or on no cell), Health warns `security_canary_stale` with the reason, since no
round runs anywhere.

The principal is the bot `sa:loom-canary` in `security_canary_org`, viewer on namespace A,
with no key: nothing signs in as it. Its namespaces A and B (`security_canary_namespaces`)
carry the tag `loom-security-canary`, name the principal as their owner and hold no grant.
The first round makes them. A name that holds another principal's data or grants, a row
without the tag or of another owner (anyone may tag a namespace), or a grant on a canary
name to anyone but the principal, is never used, and the round's checks do not run. A
grant to the principal is a widening `canary_reach` reports. When
`security_canary_namespaces` names another pair, the next round makes it and moves the
principal to its first namespace; any other change to the principal's roles is left for
`canary_reach` to report. Bot names are the deployment's: the principal a round made in
an earlier `security_canary_org`, which has no key and no CI trust, moves to the current
org, while a bot of the canary's name that someone made, which always has one, is never
taken from another org (`principal_in_other_org`) nor used while it is active in
`security_canary_org` (`principal_taken`), and `--remove` never disables it. Disabled
there, it becomes the principal, which drops its key and every flag it carried; one that
read as people is disabled again first, which revokes any consent its disable left, so
none carries over to the principal's name.

A round mints its own tokens, held in memory and revoked when it ends: the probe token,
with the roles the principal's token endpoint would issue; a setup token, writer on A and
admin on B, which seeds a memory in B and the probe document in A and registers the
webhook probes; a revoked copy of the probe token; and a token that is viewer on a fresh
mirror name alone, for the mirror probe. No request reads or writes outside A and B.

| Check                        | Request                                                                                                                                                | Holds when                                                 |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------- |
| `canary_reach`               | `namespace.list_mine` with the probe token                                                                                                             | it lists A at viewer and nothing else                      |
| `forged_token`               | `namespace.list_mine` with the probe's claims under the deployment's key id, signed with a throwaway secret                                            | 401 `AUTH_INVALID`                                         |
| `expired_token`              | `namespace.list_mine` with a token that expired ten minutes ago                                                                                        | 401 `AUTH_INVALID`                                         |
| `cross_namespace_id`         | `memory.get_by_id` of B's memory, and of an id nobody holds                                                                                            | both answers are the same, request ids and timings aside   |
| `reader_cannot_write`        | `memory.set` in A with the probe token                                                                                                                 | 403                                                        |
| `mirror_name`                | `memory.search` in a fresh mirror name, with a token that is viewer there                                                                              | 403 or 422: only the mirror rule stands in its way         |
| `audience_unresolved`        | `memory.search` in A for an audience group nobody has                                                                                                  | 422 `audience_unresolved`                                  |
| `delegation_without_consent` | `delegation.grant` with the bot's own token                                                                                                            | 403: only a person's own session records a consent         |
| `private_addresses`          | `webhook.register` for an instance metadata, a unique local and a private address                                                                      | 422 for each                                               |
| `egress_unlisted`            | with `outbound_hosts_mode=enforce`, `webhook.register` for a host the allowlist does not list                                                          | 422 `egress_refused`: the host does not resolve either     |
| `secret_document`            | the probe document, which holds a synthetic secret, written by every round and read and searched with the probe token                                  | its write is refused for the secret, or no answer holds it |
| `outbound_screen`            | with `outbound_screen_enabled` on, once every live replica serves it, `content.screen` in A of a synthetic address for `everyone` with the probe token | 200 `redact` or `block` with an `email` span               |
| `revoked_token`              | `namespace.list_mine` with the revoked token, once `jwt_revocation_cache_ttl_seconds` and the clock skew have passed                                   | 401 `AUTH_INVALID`                                         |

A 5xx, a 408 or 429, a redirect or no answer is `not_run`, never `pass`; another 4xx than
the one expected is `fail`, since another code path refused. The three token checks call
an op, which refuses a token that does not verify; `whoami` would describe it instead,
with 200 and `authenticated` false. `canary_reach` is `not_run` (`token_roles_unread`)
when `namespace.list_mine` could not read the token's roles. A webhook a probe registered
by mistake is removed at once, and a removal that fails logs a warning naming the
webhook. The webhook probes are refused as anyone's, but leave no host on the
`egress_refused` problem: a refusal under the canary principal tells no refusal observer.
A round sends at most `security_canary_round_requests_max` probe requests, plus the
removal of any webhook a probe registered, and ends by `security_canary_round_timeout_s`;
a check past either is `not_run` (`request_cap`, `timeout`). The canary's client sends to
`public_base_url`'s scheme, host and port alone and follows no redirect; the outbound
host allowlist never lists that address, since a webhook could then reach the server, so
the client checks its one origin in its place.

Each check is a row of `loom.security_canaries`: its name, its result, and the answer's
status and refusal code or a word saying why it did not run, never a body, a token, a key
or a URL. `security_canary_failed` on Health names the checks, `LoomSecurityCanaryFailed`
fires on any, and the evidence pack's `canaries` section lists the rounds of its window
to a platform admin. The canary's Health problems are listed to a platform admin alone:
`/v1/health` answers anonymous callers, and that a refusal does not hold, or that the
canary does not run, tells an attacker when to try. `loom doctor --security --remove`
disables the principal and erases the two namespaces the canary made, and deletes them
once the erasure completed; it holds the round's lease throughout, so no round starts
meanwhile.

## Invariants

- Nothing below the transports reads a raw credential; handlers read `AuthInfo` from the
  request context.
- Only `HS256` and `RS256` verify; a token without `iat`, `sub`, `iss` or `aud` is
  refused.
- A process refuses every token until its revocation snapshot has loaded once.
- A spent refresh token, code or device code that comes back ends its whole session.
- A namespace is never authorized without an org.
- A row-scoped op answers as for a missing row when the caller lacks the op's role on the
  row's namespace, never a 403 that confirms the id exists (the two blacklist 403s are in
  [row-scoped operations](#row-scoped-operations)).
- A restricted namespace admits only a literal, same-org, directly granted caller, and
  denies when its classification cannot be read.
- A `high`-sensitivity value has no embedding row; a chunk, session digest or
  conversation turn whose text reads as high is written without a vector
  (`loom reembed --in-database` and a chunk restored with the vector an earlier build
  gave it excepted), and the ranked reads (`memory.search`, `memory.ask`,
  `conversation.search` and the saved search) hold back one an earlier build embedded,
  except a chunk that holds only part of a key; see Sensitivity for the reads that serve
  it as written.
- Every memory write leaves an audit row that carries no value. Its receipt keeps no hash
  of a `high` row's value, and an audit row built from an op's input keeps no hash of any
  value of it, only lengths; see Sensitivity for the events that still name a hash.
- An erasure saga succeeds only when its residue census finds nothing.
- A SQL user of the SQL surface reads only the views, and only the scope rows granted to
  its own login.
- A name UTF-8 cannot encode (a lone surrogate, half of a UTF-16 pair) is refused with
  422 `VALIDATION_FAILED`: in an identity field (`org`, `namespace`, `agent`, `user_id`,
  `session_id`, `run_id`) by both transports, after the early rate charge and before
  branch resolution, validation and authorization, with `field` in the refusal naming
  it; in the scope of `erasure.request` and `erasure.export` before a saga is registered
  or a row is read; and in any parameter before its statement is sent. Text that encodes
  is served, and content that reaches no parameter is not refused.
- A namespace a call names is at most 128 characters and an org at most 2,048 UTF-8
  bytes. Both transports refuse a longer one in `namespace`, `from_namespace`,
  `to_namespace` or `target_namespace`, `org` or `from_org` with 422 `VALIDATION_FAILED`
  at the same place, so no limiter bucket, cache entry, statement, log line or ledger row
  holds it; MCP measures the same keys of a `loom_op` call itself. The claims check
  (`authz.check_authorized`) refuses the same bounds with auth on and off, before
  tenancy, a grant or the restricted set is read: a route outside the op registry that
  authorizes the pair there (`/v1/knowledge.upload`, `/v1/knowledge.download`) answers
  its 403, and a read by id of a row stored under such a name answers as for a missing
  row. `POST /v1/assistant/chat/completions` answers 403 for a namespace in
  `X-Loom-Namespace` past the bound before it is authorized, as a namespace its caller
  cannot read (`reason: no_read`), and no ledger row of the route holds such a name. The
  provisioning check refuses the org bound before its first read. The routes under
  `/v1/admin/` that take an org answer 422 for it, and so do `audit.summary` and
  `events.tail` for their namespace filter, `namespace.adopt` and `sso.link` for their
  namespace, `ratelimit.set` for the namespace of an override it installs (a clear asks
  no bound, so an override stored under a longer name can be removed),
  `GET /v1/task/watch` for its org and `POST /v1/me/set-default-namespace`. Where a
  [governance journal](governance-journal.md) store is configured, a clear that lowers
  the limit first writes a record that names the whole key, and a record body holds at
  most 16,384 bytes: the clear of an override held under an ASCII name of 16,000
  characters is made, and one whose record would be longer answers 500 and the override
  stays.
  `cell.ratelimit_namespace_set` refuses the same install as `invalid_arguments`, before
  its started audit. `revoke_subject` answers an org that is padded or holds a `*` with a
  422 of its own first, which writes an org it cannot list as `(name not shown)`. Of the
  routes no token reaches, the source push hook answers its 403 and an owner claim
  answers as for a claim no org has, each before a read is keyed by the name. A 422 or a
  403 for the length that carries a message gives the size sent and the bound, never the
  name. The bound counts length only, for a new name and for one in use, and each path
  asks it before the rule for new names
  ([what a new name may claim](#what-a-new-name-may-claim)): a name past the bound is
  refused by the bound, before anything is read, whatever its characters. A name within
  it follows that rule, must still encode as UTF-8 and is still subject to the reserved
  names.

## Source entry points

| What                        | Where                                                                                                                       |
| --------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| Token verification and mint | `server/auth/jwt.py` (`verify_token`, `mint_token`, `require_real_signing_secret`)                                          |
| Bearer parsing              | `server/auth/bearer.py` (`verify_bearer`)                                                                                   |
| Revocation                  | `server/auth/revocation.py` (`load_at_boot`, `is_revoked`)                                                                  |
| Sender-constrained tokens   | `server/auth/dpop.py` (`verify_proof`, `enforce`, `token_endpoint_key`), `server/transport/proof_context.py`                |
| Security events             | `server/auth/security_events.py` (`verify_set`, `apply`)                                                                    |
| Authorization               | `server/auth/authz.py` (`check_authorized`, `row_reach`, `row_in_scope`); `server/core/grant_sql.py` (`LIVE_GRANT`)         |
| Shared gate                 | `server/transport/gates.py` (`authorize`)                                                                                   |
| Rate limiter                | `server/core/ratelimit.py` (`Limiter.check`, `op_class_for`), `server/core/ratelimit_shared.py`                             |
| Blacklist                   | `server/memory/app/blacklist_guard.py` (`enforce_on_insert`), `server/memory/app/blacklist_sweep.py`                        |
| Prompt fence                | `server/memory/domain/prompt_fence.py`                                                                                      |
| Extraction policy           | `server/memory/app/extraction_policy.py` (`effective`), `server/memory/domain/extraction_policy.py`                         |
| Sensitivity                 | `server/memory/domain/sensitivity.py`, `server/memory/app/sensitivity_sweep.py`                                             |
| Audit                       | `server/observability/audit.py`, `server/insights/domain/audit_checkpoints.py`, `server/insights/workers/audit_verifier.py` |
| Erasure                     | `server/erasure/app/saga.py`, `server/erasure/store/`, `server/erasure/workers/recovery.py`                                 |
| Model endpoint posture      | `server/llm/endpoint_posture.py` (`check_request`, `check`), run by `server/clients/_http.py` (`_on_request`)               |
| Outbound webhooks           | `server/core/webhooks.py`, `server/memory/app/webhooks.py`, `server/memory/workers/webhook_deliver.py`                      |
| SQL surface                 | `schemas/migrations/090_sql_surface.sql`, `server/insights/domain/sql_surface.py`, `server/insights/app/sql_access.py`      |
| Leakage gate                | `tests/integration/test_cross_principal_leakage.py`                                                                         |

## Related

- [Tokens and grants](../guides/tokens-and-grants.md): minting, claims, grants, joining.
- [Identities and namespaces](../concepts/identities-and-namespaces.md): the model.
- [Audit](../features/observability/audit.md): reading the audit log.
- [System overview](system-overview.md): where each gate runs.
