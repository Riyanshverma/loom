# Tokens and grants

Every call carries one JWT. The token fixes the caller (`sub`), the org, the namespaces it may
read and the roles it holds. The rest of the identity tuple (`agent`, `user_id`,
`session_id`) travels per call. Rows in `loom.namespace_grants` add per-namespace roles on top
of the token. This guide holds the procedures;
[identities and namespaces](../concepts/identities-and-namespaces.md) explains the model and
[security](../architecture/security.md) the verification.

## Mint a token

| Path                                               | Who                                                                                             | Produces                                                                                                                                                                                                                              |
| -------------------------------------------------- | ----------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `loom mint-token`                                  | an operator holding the signing key                                                             | any token, for any subject (the CLI signs locally): the way to mint in another principal's name                                                                                                                                       |
| `POST /v1/admin/token.mint`                        | an `org_admin` token                                                                            | a service-account token [delegated](#delegated-tokens) from the caller's, inside the caller's own org, saved to the caller's token list; body fields `name`, `namespaces`, `roles`, `ns_roles`, `consumer`, `ttl_seconds`, `saves_to` |
| `POST /v1/me/service_accounts.create`              | any signed-in person (**Settings → Tokens**, `loom token create`, `agent.account.create_token`) | a token [delegated](#delegated-tokens) from the person's, saved to their token list: everything they belong to (`*`) or only the namespaces listed ([one token for every use](#one-token-for-every-use))                              |
| `loom login`, `loom.login()`                       | a person, on any browser                                                                        | an hour-long user token and a rotating refresh token, stored in `~/.loom/credentials` ([below](#sign-in-from-a-terminal-or-a-notebook))                                                                                               |
| `POST /v1/auth/login`, OAuth                       | a person                                                                                        | a user token for their own subject                                                                                                                                                                                                    |
| `POST /v1/auth/self-signup`                        | anyone, when `LOOM_SELF_SIGNUP=open`                                                            | a writer token on the namespace the caller claims                                                                                                                                                                                     |
| `POST /v1/auth/agent-signup` (`loom init --agent`) | a bot, when `LOOM_SELF_SIGNUP=open`                                                             | a service-account writer token on `agent-<slug>` plus a claim code that works once ([headless bots](headless-bots.md))                                                                                                                |

```bash
loom mint-token --subject my-bot --org acme --namespaces support --roles writer --ttl-days 30 --save
# ~/.loom/token
```

`loom` ships with the server package and the Docker image, not with the SDK; in a container
run `docker exec <server-container> loom mint-token ...`. Minting needs the signing key,
`LOOM_JWT_SECRET`, and access to the deployment's migrated stores. The command verifies
the paired stores and enrolls before reading the accepting cell state or signing.
Offline native minting and minting before migrations refuse. If only the keyring read
fails after successful enrollment, an ordinary mint can still sign with the root key.
Platform-admin minting also requires a fresh readable fleet and a recorded audit event. A fresh clone gets a development
secret from `.env.example`.
`loom mint-token` and `loom doctor` warn while it is in use, and a deployment with auth on
refuses to start with it (except the `make dev` stack).

| Flag                       | Default      | Meaning                                                                                                                                                                                                                                                                                                                                                               |
| -------------------------- | ------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--subject`                | _(required)_ | The principal (`sub`), recorded on every ledger row. `-`, an empty or padded name, a grant principal's spelling (`user:`, `group:`, `agent:`, `everyone`) and `unmapped:` are refused.                                                                                                                                                                                |
| `--org`                    | _(required)_ | The org. `*` is a cross-org wildcard.                                                                                                                                                                                                                                                                                                                                 |
| `--namespaces`             | none         | Readable namespaces, space- or comma-separated; `*` reads every namespace of the org. `-` names no namespace and is refused. Exclusive with `--namespace-role`.                                                                                                                                                                                                       |
| `--roles`                  | `writer`     | `viewer`, `writer` and/or `admin`, applied to every namespace the token names.                                                                                                                                                                                                                                                                                        |
| `--namespace-role NS=ROLE` | none         | Repeatable. Makes a **scoped** token: exactly these namespaces, in this order (the read priority), each with its own role (`ns_roles` claim).                                                                                                                                                                                                                         |
| `--saves-to NAMESPACE`     | none         | Where the token's calls that name no namespace save (`saves_to` claim): a memory namespace it names and may write. Not with `*` ([where it saves](#one-token-for-every-use)).                                                                                                                                                                                         |
| `--ttl-days N`             | none         | Lifetime. Without it the token has no `exp` and lives until revoked; use a TTL for anything that leaves your machine, and re-mint on a schedule.                                                                                                                                                                                                                      |
| `--read-scope`             | none         | `namespace`, `own_user` or `own_session`: the widest read the token may make ([read scope](#read-scope)).                                                                                                                                                                                                                                                             |
| `--read-user-id USER_ID`   | none         | Pin every read to one end user; a request naming another user is refused.                                                                                                                                                                                                                                                                                             |
| `--traffic-class`          | none         | `production`, `interactive` or `bench`: the rate buckets, ClickHouse priority, LLM-tier policy and cost column the token's calls use. Omitted, the namespace row decides.                                                                                                                                                                                             |
| `--consumer NAME`          | none         | Bind the consumer tag: every call is attributed to `NAME` whatever its body says.                                                                                                                                                                                                                                                                                     |
| `--service-account`        | on           | Mark the token as a service account (`sa: true`). It owns no namespace its first write registers ([registering a namespace](../features/namespaces-and-sharing.md#registering-a-namespace)): a person's token takes `--user-token`, and a bot that sets a namespace up calls `namespace.register` before its first write, or completes it later with `--roles admin`. |
| `--user-token`             | off          | Mint a person's token instead, which owns a namespace its first write registers unless its subject starts with `sa:` in any case or it is pinned with `--read-user-id`.                                                                                                                                                                                               |
| `--save [PATH]`            | off          | Write the token to `PATH` (default `~/.loom/token`, mode `0600`, `~/.loom` created `0700`) and print the path. The SDKs, the CLI importers and the plugin hooks read that file.                                                                                                                                                                                       |
| `--json`                   | off          | Print a JSON summary (with `jti`) instead of the bare token.                                                                                                                                                                                                                                                                                                          |

Without `--save` stdout is the bare token, so `TOKEN=$(loom mint-token …)` works. The
[CLI reference](../reference/cli.md) lists every flag as the parser defines it.

## Sign in from a terminal or a notebook

People who never open the dashboard sign in with the OAuth device grant. It
works the same with the password form and with [single sign-on](../operations/sso.md),
and on a machine with no browser (an SSH box, a remote notebook kernel):

```console
$ loom login --server https://loom.example.com
To sign in, open https://loom.example.com/oauth/device and enter the code BCDF-GHJK
$ loom whoami
$ loom logout
```

Open the URL on any device, sign in, check that the code matches, and approve.
In Python the same flow is `loom.login("https://loom.example.com")`. With
only the SDK installed (`pip install clickhouse-loom`), the commands are
`python -m loom login`, `python -m loom whoami` and so on. The `loom` command
comes with a checkout of the server (`pip install -e .`), and it needs the
SDK beside it for these.

The session is stored in `~/.loom/credentials` (mode `0600`): a one-hour
access token and a refresh token that rotates on every use. An `Agent` given
no `api_key` and no `LOOM_API_KEY`, talking to that server (`base_url=` or
`LOOM_BASE_URL`), uses it and refreshes as it goes. If a
spent refresh token is ever presented again, the server ends the whole
session. `loom logout` revokes it on the server. `--profile NAME` (or
`LOOM_PROFILE`) keeps sessions for several servers side by side; a profile's
token is only ever sent to the server it signed in to.

`loom login` takes the server's address alone: scheme, host, port and path,
with an `@` in the path written `%40`. Given any other address, such as one
that holds a `user:password@`, a query or a fragment, it sends nothing and
stores nothing. Its refusal names the address to give where it can tell one,
and otherwise says how to write the address. `loom login`, `loom whoami` and
the messages of the Python SDK (the client, its transport and the commands of
`python -m loom`) show a server's address without any `user:password@`, query
or fragment, as a printed command does. A Python client built on an address
that holds a `user:password@`, and a `loom` command given one, send nothing to
it: the client refuses it when it is built, and a command ends with a line
that says how to write the address or, for `loom init` and `loom demo`, that
the address holds a credential. A bot login of the Python SDK is refused the
same way when it is built. A session of the Python or TypeScript SDK stored
under an address that holds an `@`, or `%40` in its host part, is sent
nothing: reading its token, a call through it and a `loom` command that takes
it name the `loom login` to run again, and signing out forgets it without
asking the server. The TypeScript SDK leaves the host part to `URL`, the
parser its requests are sent with: a session stored under an address that
holds `%40` and that `URL` does not read is sent nothing.

A command `loom` prints for you to run next repeats the `--server` you gave as
the address without any `user:password@`, query or fragment. Where it cannot
show the address it prints `<server-url>`, which stands for the server's
address written without `user:password@`: write that in its place before you
run the command. `loom login` signs in at `--server`, else `LOOM_BASE_URL`,
else localhost, and replaces the session its profile holds, so a sign-in hint
for a run given `--profile` and no `--server` names the server of that
profile's session. A hint for a run given neither option names the server of
the session stored without `--profile` when `LOOM_BASE_URL` is unset; when it
is set, `loom login` signs in there, as the run did, and the hint names no
server. A sign-in hint never repeats `--org`, which at `loom login` picks the
org's cell. A message of the Python, TypeScript, Go or Rust SDK that tells you to sign
in names the whole command, such as
`loom login --server https://loom.example.com --profile work`: the server the
session was at or the client was built for, and the profile the client holds.

**CI and services** have no one to approve a code. Give them a token that reads
only the namespaces they need instead, made under **Settings → Tokens** (_Only what you
choose_), with `loom token create --namespace …`, or by an operator. Pass it as
`LOOM_API_KEY`, which takes precedence over a stored session:

```bash
loom mint-token --service-account --subject sa:ci --org acme \
  --namespace-role support=writer --ttl-days 30
```

## Read the claims

| Claim                                                  | Meaning                                                                                                                                                                                                                                                                                                                                           |
| ------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `sub`                                                  | The principal. Service-account subjects created from the dashboard start with `sa:`. A token whose `sub` is `-`, is empty or has whitespace around it, or is spelled like a grant principal or `unmapped:` is refused (401 `AUTH_INVALID`).                                                                                                       |
| `org`                                                  | The org; `*` reaches every org.                                                                                                                                                                                                                                                                                                                   |
| `namespaces`                                           | The readable set, in order; `["*"]` reads every namespace of the org.                                                                                                                                                                                                                                                                             |
| `roles`                                                | The flat role list, applied to every readable namespace.                                                                                                                                                                                                                                                                                          |
| `ns_roles`                                             | Scoped tokens only: namespace → role. Authoritative: it replaces `roles` and the grant lookup for those namespaces.                                                                                                                                                                                                                               |
| `ns_write`                                             | Optional writable subset of `namespaces`, set through `mint_token(write_namespaces=…)` in `server/auth/jwt.py`; no CLI flag. Absent = writes follow reads.                                                                                                                                                                                        |
| `read_scope`, `read_user_id`                           | The read ceiling and the pinned end user.                                                                                                                                                                                                                                                                                                         |
| `traffic_class`, `consumer`                            | Bound traffic class and consumer tag. An assistant answer token carries the class of the answer it serves; ordinary delegation never copies the class.                                                                                                                                                                                            |
| `sa`                                                   | `true` for a service account, `false` for a user token.                                                                                                                                                                                                                                                                                           |
| `jti`                                                  | The token's id: stamped on the audit and exposure ledgers as `token_id`, and the handle `loom revoke-token --jti` takes. Not a secret.                                                                                                                                                                                                            |
| `parents`, `parent_subjects`, `parent_iats`, `creator` | Delegated tokens only: the ids, `sub`s and `iat`s of every ancestor token (`parents` also names a third-party MCP client's session), and the person whose live grants the token is rechecked against ([delegated tokens](#delegated-tokens)).                                                                                                     |
| `reads_as_creator`                                     | Boolean, absent means false: an explicitly minted personal-agent or assistant answer token names its creator for mirrored permission checks. Ordinary delegation never copies it.                                                                                                                                                                 |
| `live_accounts`                                        | Boolean, absent means false: a personal-agent token that also carries `reads_as_creator` searches its creator's connected accounts live, and reads on-behalf-of sources upstream, as its creator ([My coding agent token](#my-coding-agent-token)). A token without `reads_as_creator` names nobody with it. Ordinary delegation never copies it. |
| `reads_as_bot`                                         | Boolean, absent means false: an assistant answer token minted from a registered bot's own token reads mirrored documents through the bot's `reads_as` mappings, as that token does. Ordinary delegation never copies it.                                                                                                                          |
| `exp`                                                  | Expiry, when minted with a TTL.                                                                                                                                                                                                                                                                                                                   |
| `iss`, `aud`, `iat`                                    | `LOOM_JWT_ISSUER` (`loom`), `LOOM_JWT_AUDIENCE` (`loom-platform`), issued-at.                                                                                                                                                                                                                                                                     |

`sub` is never empty or blank, never starts or ends with whitespace and is never `-`. A
flat token leaves `ns_roles` out or sends null; any other `ns_roles` is an object with at
least one entry. `loom mint-token` signs no other token, and the server answers one with
401 `AUTH_INVALID`.

The JWT header's `kid` names the signing key. `GET /v1/whoami` shows what the server
verified for a token: the first thing to check when a call is refused. Its `roles` are
the claim as minted, and its `wielded_roles` the flat roles the checks count: a
`platform_admin` the token does not
[wield](../architecture/security.md#who-wields-platform_admin) counts as `writer` there,
and a token with `ns_roles` acts by those, which it lists in `ns_roles` as minted, beside
`saves_to`, the namespace a call that names none saves to. The gate caps a scoped token's
role on a namespace at a grant its subject holds there, and a delegated token's at its
creator's grant; `namespace.list_mine` answers such a token's role on each of its rows as
`token_role`, the gate's own answer, which the dashboard acts on and `loom namespace list`
prints beside a higher grant (`admin (token: writer)`, or `admin (token: none)` where the
token holds no role there).

To check what the current token can access, call
[`namespace.list_accessible`](../reference/operations/namespace.md#namespacelist_accessible).
It lists readable namespaces and the token's highest role in each.
For a wildcard token, `wildcard_role` gives the default role on standard
namespaces covered by the wildcard. Restricted namespaces and collections
have separate access rules. When a read the list needs (a grant, the collections the
token reads) fails without an outage, it answers 503 `BACKEND_UNAVAILABLE`, retryable,
rather than a shorter list.

> **Warning: wildcards are wide.** `org="*"` or `namespaces=["*"]` reads everything below
> it. Mint them only for operator tooling. They never count for a
> [restricted namespace](#restricted-namespaces-classificationrestricted).

### Signing keys

`LOOM_JWT_SECRET` is the root secret. It signs and verifies as kid `default` (HS256);
the sealing root, `LOOM_SEALING_SECRET`, seals every stored credential and every other
signing key ([Security](../architecture/security.md#the-sealing-root)).
The other keys live in `loom.signing_keys`, added by `loom signing-key rotate`
([rotate](#revoke-and-rotate)). Every process re-reads them every
`LOOM_JWT_KEYRING_REFRESH_SECONDS` and records that interval in `loom.keyring_readers`;
the newest active key signs. A PEM `LOOM_JWT_SECRET` signs RS256 as kid `default`.

| Setting                            | Meaning                                                                                                                             |
| ---------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_JWT_SECRET`                  | The root secret: kid `default`. It seals no stored credential.                                                                      |
| `LOOM_JWT_KEYRING_REFRESH_SECONDS` | Seconds between re-reads of `loom.signing_keys` (default 30, at least 1). `rotate` waits out twice the slowest process's.           |
| `LOOM_JWT_PUBLIC_KEYS_JSON`        | `{kid: PEM public key}` of a gateway whose RS256 tokens this deployment accepts; a token without a `kid` is looked up as `default`. |
| `LOOM_JWT_TRUSTED_ISSUERS`         | Extra accepted `iss` values, for a gateway minting Loom-shaped tokens.                                                              |
| `LOOM_JWT_LEEWAY_SECONDS`          | Clock-skew tolerance on `iat` / `exp` (default 30).                                                                                 |

`/v1/.well-known/jwks.json` serves the public keys of the keyring's RS256 keys.

Verification accepts only `HS256` and `RS256`; `alg=none` is rejected. The
[configuration reference](../reference/configuration.md#auth) lists every auth setting.

## Choose roles

Roles are ordered; a higher role satisfies every check for a lower one. Each op declares its
`required_role` (`GET /v1/operations`, and the [operations reference](../reference/operations.md)).

| Role             | Grants                                                                                                                                                                                                                                                                                                                                                                                                             |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `viewer`         | Read.                                                                                                                                                                                                                                                                                                                                                                                                              |
| `writer`         | Read and write memory, knowledge and the other data planes.                                                                                                                                                                                                                                                                                                                                                        |
| `admin`          | Administer the namespace: grants, configuration, policy, restore into it. Not org-wide visibility.                                                                                                                                                                                                                                                                                                                 |
| `org_admin`      | Every standard namespace of its own org, never a restricted one, a repository or another org's, with the org's accounts and its org-wide views (for example `cost.summary` without a namespace). Administers access (the grant ops and adoption) on every namespace of its org but a personal collection. Carried from sign-in by the org's org admins ([org admins](#org-admins)).                                |
| `platform_admin` | Every namespace of every org but restricted ones and repositories (which it reads), and the cross-org operator views. Conferred at login to the handles in `LOOM_PLATFORM_ADMINS`, to its emails only when an IdP verified them, and to members of the IdP group `LOOM_OIDC_PLATFORM_ADMIN_GROUP` names; to every token of a bot registered `--platform-admin`; minted only for a service account, with an expiry. |

Grants carry only `viewer`, `writer` or `admin`, and so do tokens, except an
[org admin's](#org-admins) and a `platform_admin` one. A `platform_admin` token is a bot's
([Bots and CI](../operations/sso.md#bots-and-ci)) or one minted with
`loom mint-token --platform-admin --subject sa:<name> --ttl-days <n>`, which refuses a token
that never expires. The role spans every org, so `/v1/admin/bots.create` registers such a
bot only for a person every org of the namespace directory, and on a cell every org the
cell holds, admits ([whom an org admits](../operations/sso.md#platform-admins)), and an
operator on the host registers it otherwise (`loom bot create --platform-admin`).

### Org admins

An org admin administers one org: every standard namespace of it, as if it held an admin
grant on each, the accounts on the dashboard's **Users** page and the org-wide views and
settings. A restricted namespace stays out of its reach unless it holds a direct grant
there and its token names it, as for anyone; so do repositories, which their maintainers
administer, collections and every other org. The org-wide views (`audit.list` or
`cost.summary` without a namespace, for example) leave out the same namespaces: a
repository shows there only when the org admin's token names it, a grant admits it or the
repository is readable org-wide. A platform admin administers every org.

An account becomes an org admin, from its next sign-in, when:

- it redeems its org's owner claim, the first org admin of an org that `org.create` or a
  self-service sign-up made;
- it is a personal org's first account, made by its owner's first sign-in
  ([personal orgs](../operations/sso.md#personal-orgs));
- it signs in through the org's own
  [sign-in connection](../architecture/security.md#an-orgs-own-sign-in-connection) as a
  member of the connection's `admin_group`;
- an org admin of the org makes it one: **Make org admin** on the **Users** page, or
  `org.admin.add` with `org` and `subject`;
- a platform admin makes it one: the same page, or `org.update` with `add_org_admin`.

Every way but the connection's admin group writes a row of `loom.org_admins`, which a cell
keeps, or, with no router, a deployment under the ClickHouse authority. A Postgres-authority
deployment with no router keeps none: there every change to them and the mint below refuse,
and only a connection's admin group or a gateway's `roles` claim gives the role.

On a deployment where nobody signs in, the operator mints an org admin's token with
`loom mint-token --org <org> --subject <account> --roles org_admin`, which refuses a
subject that is not an org admin of that org, and a token of org `*`, which administers no
org. A token with `admin` on every namespace (`--namespaces '*' --roles admin`) is not an
org admin: an org's own ops refuse it and say how to make one.

The account must already exist in the org. Removing one (**Remove org admin**,
`org.admin.remove`, or a platform admin's `org.update` with `remove_org_admin`) ends its
tokens that carry the role: at once on the server process that made the change, and on the
others at their next revocation refresh (`LOOM_JWT_REVOCATION_CACHE_TTL_SECONDS`, 30 s by
default). Its next sign-in carries only its own grants.
`org.admin.remove` refuses the org's last org admin (409 `PRECONDITION_FAILED`,
`reason: "last_org_admin"`); a platform admin's `remove_org_admin` does not. Each change is
audited. `org.admin.add` and `org.admin.remove` answer `changed`, which the audit row
records: false when the account already was an org admin, or an earlier call had removed
it.

The reach holds on the token its principal uses itself: a password, dashboard or
`loom login` sign-in. A delegated or scoped token minted from it, a token used for another
subject, and a third-party MCP client's OAuth session keep their claim and grants on
namespaces, and cannot change the org's org admins, its sign-in connection, its token
issuers or its email domains, erase or export across the org or erase a namespace outside
their claim and grants, preview a speaker's rows across namespaces, list its legal holds,
adopt an orphaned namespace or push its SCIM groups. They keep the role for the org's other
settings, and the org-wide views show them what their claim and grants reach. The org-wide
reads of an org admin's own token leave out each restricted namespace and repository its
claim or a grant does not reach; its erasure of a user still reaches every namespace that
holds the user's rows. On the dashboard, the namespace picker and **Namespaces in your org**
list the org's memory namespaces for an org admin, and a link to one opens. The account menu names
the role a token carries, **Org admin** or **Platform admin**
([what an org admin reaches](../architecture/security.md#what-an-org-admin-reaches)).

## Namespace access

**Membership is the read boundary.** A token that can read a namespace reads every row in
it, whichever agent wrote it; `agent` is authorship, and passing it on a read only narrows.
A call on `(org, namespace)` is allowed when:

1. the namespace is not restricted (otherwise see
   [restricted namespaces](#restricted-namespaces-classificationrestricted));
2. for a **scoped** token (`ns_roles`): its role for that namespace reaches the op's role,
   and a write also needs the namespace in `ns_write` when the token has one. Nothing else
   widens it, except that a viewer grant lets it read a code namespace and make a
   member's writes in a repository it names (below), and that an agent
   of a workload trust settles the conflicts of its own namespace
   ([resolving conflicts](../features/memory/conflicts-and-refusal.md#resolving-conflicts));
3. for a **flat** token: the token covers the namespace (`namespaces` for reads, `ns_write`
   for writes) and a role in `roles` reaches the op's role, or a live grant on the
   namespace does. A token that wields `platform_admin` covers every namespace of every
   org but a repository (a namespace with a repository entry), whatever `namespaces`
   names and whatever grant its subject holds there, as a `*` claim covers its own org's;
   `ns_write` still bounds its checks at writer or above. A token wields the role when it
   is flat, not delegated, acts for no other subject and comes from no sign-in session or
   from Loom's own (the dashboard, `loom login`). On any other token, a third-party MCP
   client's OAuth session included, the role counts as `writer` at every check: the token
   keeps its claim and grants and nothing more
   ([who wields the role](../architecture/security.md#who-wields-platform_admin)). A token
   of an org admin covers every namespace of its own org but a repository the same way,
   under the same conditions ([org admins](#org-admins)).

A repository's members also write its team rows with a viewer grant: `memory.set`, and
`memory.update` and `memory.delete` of their own rows. The token's own claim must reach
the repository: a scoped token's `ns_roles` names it, a delegated token's `namespaces`
covers it, and `ns_write`, on a token that has one, holds it.

A scoped token called without `org` and `namespace` in the body answers
400 `IDENTITY_INCOMPLETE`: its authority is per namespace. The exceptions are ops that read
no namespace (`namespace.browse`, `grants.pending_for_me`, `code.repos`, …), ops
addressed by a row id, the listings that scope themselves to the token's namespaces
(`audit.list`, `erasure.list`), and the ops whose handler checks each namespace they name:
those pass on the token's best namespace role, inside the token's own org only. Each of
the last acts only on a namespace the token's role map reaches, at the role it needs
there, and refuses any other with 403 `AUTH_INSUFFICIENT`:

- `memory.copy_to`: viewer on the source, writer on the target.
- `memory.cross_promote`: admin on both.
- `namespace.register`: admin on a registered namespace, writer to complete one a first
  write registered, and writer on a new name, which the map must name.
  `namespace.restore` likewise: admin on a registered target, writer on a new one. A
  delegated token's creator must also hold the role, so a delegated scoped token
  registers no new name and restores into no new target.
- `collection.create`: writer on the new collection's name, and on the parent it names.
- `namespace.join`, `namespace.leave`, `namespace.cancel_request` and
  `namespace.mark_seen`: a namespace the map names. A join writes a grant for the token's
  subject and does not widen the token.

[Operations whose handler checks the namespaces](../architecture/security.md#operations-whose-handler-checks-the-namespaces)
has the checks. A scoped token's `namespaces` order is the search order across tiers.

A token can read a shared namespace and write only its own:

```
namespaces = ["team-shared", "agent-private"]
ns_write   = ["agent-private"]
```

### Read scope

`read_scope` bounds how far one read reaches inside a namespace. `memory.search`,
`memory.search_trace`, `memory.ask`, `memory.recall`, `context.pack` and `profile.render`
take it in the body; a token's `read_scope` claim is a ceiling the body can narrow but not
widen.

| `read_scope`          | A read returns                                        |
| --------------------- | ----------------------------------------------------- |
| `namespace` (default) | every row of the namespace                            |
| `own_user`            | rows written under the `user_id` the request names    |
| `own_session`         | rows written under the `session_id` the request names |

Mint `own_user` (with `--read-user-id` where one token serves one end user) for an agent
that serves many users through one credential, so one user's prompt cannot pull another
user's memories:

```bash
loom mint-token --subject support-bot --org acme --namespaces support --roles writer \
  --read-scope own_user --ttl-days 30 --save
```

The end user a token is pinned to is part of its caller: its MCP session state, its
session's run and its stored idempotent answers are shared with the subject's tokens
pinned to the same end user and kept apart from those of its tokens pinned to another end
user or to none, and a stored answer is also kept apart by each party a call runs through
([sessions and identity](../reference/mcp.md#sessions-and-identity),
[idempotency](../reference/http-api.md#idempotency)).

A scoped read without the `user_id` / `session_id` it binds to is 400
`IDENTITY_INCOMPLETE`, never silently widened. A token scoped below the namespace binds
every op's reads, not only the ones that take `read_scope` in the body: `user_id="*"` is
refused, a pinned token's write naming another user is refused, another user's
`memory_id` reads as not found, and an op that cannot bound its
answer to the user (the entity graph, conversation reads, exports, admin ops) is 403
`AUTH_INSUFFICIENT` ([read scope inside a namespace](../concepts/identities-and-namespaces.md#read-scope-inside-a-namespace)).

## Give and take away grants

`loom.namespace_grants` holds one row per `(org, namespace, subject)`: a role on one
namespace above what the token carries. Grants add; where the subject holds one, a
token's claim goes no further than it.

| Op                      | Role               | Does                                                                                                                                                                                                                                                                                                                                                                                           |
| ----------------------- | ------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `grants.create`         | admin              | Give `subject` a `role`, until `expires_at` when one is sent, with a `reason` that `grants.list` shows. Below the subject's current role it answers 409 `GRANT_WOULD_DOWNGRADE` unless `replace: true`.                                                                                                                                                                                        |
| `grants.invite`         | admin              | Give a person a `role` by login handle or email: a handle that owns an active namespace or holds a live grant, or a verified email, is granted at once; any other email gets a single-use invitation link, or, under single sign-on only, a grant as typed. Any other handle is refused (404). A request with no token, which only auth off serves, grants any other handle or email as typed. |
| `grants.accept_invite`  | a signed-in person | Accept an invitation link; its role goes to the account the caller signs in as.                                                                                                                                                                                                                                                                                                                |
| `grants.list_invites`   | admin              | The open invitations, each marked `stopped` when its maker's grants, account or tokens no longer stand behind it, so it admits nobody now; it stays listed until it is cancelled or expires.                                                                                                                                                                                                   |
| `grants.cancel_invite`  | admin              | Withdraw an open invitation.                                                                                                                                                                                                                                                                                                                                                                   |
| `grants.revoke`         | admin              | Remove a grant; on a restricted namespace the grants of tokens the subject minted there go too.                                                                                                                                                                                                                                                                                                |
| `grants.list`           | viewer             | The namespace's grants.                                                                                                                                                                                                                                                                                                                                                                        |
| `grants.resolve`        | admin              | For each login handle, email or service account sent, the live grant on the namespace that admits the person, or `null` ([reconcile with an external directory](#reconcile-grants-with-an-external-directory)).                                                                                                                                                                                |
| `grants.approve`        | admin              | Activate a pending join request. Below the subject's current grant it answers 409: an approval never asks to lower one.                                                                                                                                                                                                                                                                        |
| `grants.pending_for_me` | viewer             | Requests waiting on the caller's approval: those in the namespaces they administer and, for a flat admin or org admin token, those on a namespace with no admin (`has_admin: false`), each only where the token passes the gate `grants.approve` checks.                                                                                                                                       |

```bash
curl -s "$LOOM_BASE_URL/v1/grants.create" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"org":"acme","namespace":"team-shared","subject":"sa:triage","role":"viewer"}'
```

- **A grant ends at its expiry.** Past `expires_at`, every read that decides access counts
  the grant as gone, as if revoked, with no job to run: `grants.list` drops it, and from
  the next request in every process a token's claim there is capped at no access, since a
  cached grant map past an expiry it counted is read again. The row stays as written.
  Over a live grant, a `grants.create` or `grants.invite` that sends no expiry or no
  reason keeps the grant's, so adding a person again never makes their grant last for
  good; `replace: true` writes them as sent, with no expiry when it sends none. A
  member's request for more, an approval and a revoke keep the grant's own. A namespace
  keeps an admin with no expiry: revoking, lowering or giving an expiry to the last one
  answers 409, as for its last admin. Make another member an admin with no expiry first,
  with `replace: true`, since a create without it keeps their expiry; in the dashboard's
  members dialog, the calendar button on a member's row removes their end date. An
  invitation link carries no expiry or reason, so `grants.invite` refuses either for an
  email that would get a link.
- **A claim goes no further than the grant.** Where the subject holds a grant row on a
  namespace the token names, of any status, the claim is capped at that grant: a
  `grants.revoke`, a `replace: true` lowering, `namespace.leave`, `loom claim-release` or
  a restore ends every older token's claim there at once in the server process that made
  it and within `LOOM_ACL_WATERMARK_POLL_SECONDS` (1 s) in every other process, on that
  server or another, and a pending or rejected request caps it at no access. A scoped
  token keeps its own role there, capped at the grant. A namespace an operator named at
  mint that was never granted to the subject keeps its claim; revoke the token for that.
  No grant caps a `*` claim or a platform admin's own authority.
- **A grant under an email reaches the account only once the email is verified.** An SSO
  account's email is verified (the identity provider vouched for it), and so is an email
  linked to a password account (`loom sso adopt`, `loom sso link`, a password link, or its
  owner proving the password from an SSO sign-in). A self-signup email is not: whoever
  typed the address first does not hold the grants written under it, which still cap
  that account's claims. Grant a self-signup account under its login handle, the namespace
  it signed up with, or invite its email with `grants.invite`, whose link the person
  accepts signed in. A `grants.revoke` of an address no verified account holds, and that
  never held a row of its own on the namespace, takes the rows stored under each
  unverified account naming it, and the grants there of the tokens those accounts made.
  When the address held a row of its own there, its revoke also takes the grants of the
  tokens those accounts made there, unless one still holds an active grant of its own.
- **A grant under an address reaches the person who proved it as an alias.** Once a person
  proves an address as their
  [verified alias](../features/knowledge.md#a-persons-email-aliases), a grant stored under
  it admits them, one made before the proof included, while the alias admits them: their
  account is active with a verified email and no other account holds the address. An
  address with a letter beyond ASCII is the exception: grant it again once the alias is
  verified, which writes the grant under the person's login name. A removal of the alias
  ends it as a revoke does, within `LOOM_ACL_WATERMARK_POLL_SECONDS` in every process. A
  registry row whose write moves no grants watermark (a first write's registration,
  `loom namespaces-adopt`, a new collection's directory row) ends it within
  `LOOM_GRANT_CACHE_TTL_SECONDS` (10 s) instead when its owner is the address.
- **Registering is owning.** `namespace.register` makes the caller the namespace's `admin`.
  With self-signup (`LOOM_IDENTITY_PROVIDER=trust-network`) the first principal to claim a
  name owns it; `loom claim-release --org <org> --namespace <ns>` revokes its grants,
  clears the owner and deactivates it, and removes the namespace from every bot
  registered on it. A release that answered a 5xx error has not finished: send it again.
  The name stays reserved
  (its memories are kept, and whoever claimed it next would own them); erasing the
  namespace removes the data but not the reservation.
- **Restoring into a namespace needs its admin.** `namespace.restore` into an existing
  namespace, active or soft-deleted, needs an admin of it. A collection name (`col-…`, or
  `@me`) is refused, as `namespace.register` refuses one.
- **Taking back a soft-deleted name needs its admin.** `code.repo.add`,
  `code.repo.add_branch` and `tracker.source.add` register a soft-deleted namespace of
  their own kind again only for a caller the gate admits there at admin, as
  `namespace.register` does; a soft-deleted namespace of another kind is in use to them,
  as its data keeps that kind's rules. On a restricted name that is a token that names it
  or a sign-in, its own role at admin and a direct admin grant. A sign-in counts on a
  soft-deleted restricted namespace only where the person holds a live direct `admin`
  grant there, so the sign-in of an org admin or platform admin who administers it takes
  it back; a `writer` sign-in's own role stays below admin, as on a live restricted
  namespace.
  The name comes back live, registered as the add asks, with the retention, review rule,
  cost caps and capture choice it had. A restricted name stays restricted, with a `closed`
  join rule it had: a repository is widened with `code.repo.set_access` and its `confirm`;
  a tracker source is refused a standard namespace there (`BAD_NAMESPACE`), since a tracker
  namespace's restriction also decides what its source reads. Its grants come back with
  it, as they stay with a live namespace that is narrowed: an admin who takes a standard
  name back restricted lists its members with `grants.list` and revokes those it no
  longer wants.
- **Service accounts inherit.** An `sa:` subject with no grant of its own on a namespace
  uses its creator's grant there, so a token minted from the dashboard follows the person
  who made it, including into namespaces they join later. Restricted namespaces are the
  exception. While the account's own grant cannot be read its creator's is not used: the
  gate refuses a call that needs the grant, as it does for any grant it cannot read, and
  the call can be sent again. Tokens minted since delegation landed inherit through their
  `creator` claim ([delegated tokens](#delegated-tokens)). Such an account's
  `namespace.join` for its creator's role or less, off a restricted namespace, changes
  nothing: a grant of its own would replace the creator's.
- **Pending grants do nothing** until approved.

### Field classes on a grant

A facet field a source profile declares with a class reads as `masked` to a reader whose
grant does not list the class ([field classes](../architecture/sharing.md#field-classes)).
`grants.create` takes `field_classes`: the classes the subject reads unmasked on the
namespace, among `contact`, `customer_id`, `security_posture` and those
`LOOM_FIELD_CLASSES_CUSTOM` defines (others are refused 422 `field_class_undefined`,
except one the grant already lists, so a class removed from the setting can still be
kept or cleared). Leaving the field out keeps the classes of the subject's live grant,
so a role change keeps them; `[]` clears them, and a revocation ends them. An admin of
the namespace reads every class, and a token's claims never add one. An op call or a
download a bot or a trusted caller carries for someone shows a class only where the
grant of that bot, or of the trusted caller's own subject, lists it too. `grants.list`
answers each person's `field_classes` and every class the deployment defines in
`defined_field_classes`; the dashboard's members dialog lists a member's classes and
changes them from the eye button on the member's row.

```bash
curl -s "$LOOM_BASE_URL/v1/grants.create" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"org":"acme","namespace":"support","subject":"jane@example.com","role":"viewer","field_classes":["contact"]}'
```

The same grant from the Python SDK, on an agent bound to the namespace, and from the CLI:

```python
await agent.grants.create("jane@example.com", "viewer", field_classes=["contact"])
```

```bash
loom call grants.create --org acme --namespace support subject=jane@example.com role=viewer \
  field_classes:='["contact"]'
```

Until every live server runs the build that masks, a grant that lists a class is refused
503 `OVERLOADED` `rollout_incomplete`; send it again after the retry. A grant that names
an undefined class is refused 422 first, so it is never asked to retry.

### List every grant

`grants.list` answers one row per person, newest grant first: a login handle, the verified
email tied to it and an address the person holds as a
[verified alias](../features/knowledge.md#a-persons-email-aliases) fold into one row, the
other spellings in `also`. A person with an active grant reads `active` at their highest
active role, with any request of theirs in `pending_role`. A row stored under an alias's
address before the person proved it counts as theirs, as the gate admits them by it,
except at an address with a letter beyond ASCII, by which the gate admits nobody: such a
row sets no role and stays in `also`, and a person with no other row is listed by it,
under the address. A page holds up to `limit` rows (default 100, at most 500). When
more people follow, the answer carries `truncated: true` and a `next_cursor`; send it back
as `cursor`, with the same `org` and `namespace`, until `next_cursor` is null. A person is
folded before the page is cut, so no page splits one. The cursor names the namespace it
was issued for under a MAC keyed by `LOOM_JWT_SECRET`: on another namespace, edited, or
after the secret is rotated, it is refused with 422. `agent.grants.list` in the Python SDK
walks every page, up to `max_pages`.

- **A cursor is a place in the list, not a snapshot.** A grant written during a walk (a new
  grant, a role change, an approval) moves to the front of the list, which the walk has
  passed, and a revoked one drops out. A `grants.revoke` takes the person's row under
  every verified spelling, so no older spelling brings them back; a `namespace.leave`
  drops only the caller's row under their exact subject, so one under their verified
  email can. A tie between a login and an email made between pages can hide the person it
  joins, not even listed in `also`, and a tie removed can list them twice. Everyone else
  comes back exactly once; a walk started after the change sees it.
- **A failed read fails the call.** The answer is 503 `BACKEND_UNAVAILABLE` when ClickHouse
  is unreachable, 503 `OVERLOADED` with a `Retry-After` header when it is short of memory
  or every pooled connection is busy, and 504 `BACKEND_TIMEOUT` past the read deadline,
  never a list with people unfolded. Retry with the same cursor: it holds only a position.
- **A server without paging cannot say the list is whole.** An answer without `truncated`,
  or one that names `cursor` in `ignored_args`, comes from a server that does not page
  `grants.list`; a client walking the pages stops there with an error, as the SDK does.
- **Every page reads the whole namespace.** A page groups all of the namespace's live grants,
  scans the org's account directory for their ties and reads the verified aliases at every
  address ever granted there, so a late page costs what the first does: under ClickHouse two
  statements, and a third when an alias is found (its admission); under the Postgres
  authority up to five (the verified aliases, the admission of an alias found, the subjects
  ever granted there, their accounts and the page).

`grants.list_invites`, `admin.users`, `namespace.list` and `erasure.list` page the same
way: send `next_cursor` back as `cursor` with the same filters until it is null. A cursor
issued under other filters is refused with 422. The [operations
reference](../reference/operations.md) gives each list's order.

### Reconcile grants with an external directory

A program that keeps a namespace's grants in step with a list of people kept elsewhere, such
as an identity provider group or a code host team, asks `grants.resolve` which of them a
live grant on the namespace already covers, and grants only the rest. Matching the rows of
`grants.list` against the emails it holds does not work: a grant made to a verified email,
or to a person's verified alias, is stored under the account's login handle, and
`grants.create` answers the spelling the request used.

```bash
curl -s "$LOOM_BASE_URL/v1/grants.resolve" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"org":"acme","namespace":"team-shared","subjects":["alice@example.com","bob@example.com"]}'
```

```json
{
  "rows": [
    {
      "asked": "alice@example.com",
      "subject": "alice",
      "role": "admin",
      "status": "active",
      "granted_at": "2026-03-02T09:15:00",
      "granted_by": "carol"
    },
    {
      "asked": "bob@example.com",
      "subject": null,
      "role": null,
      "status": null,
      "granted_at": null,
      "granted_by": null
    }
  ]
}
```

The program grants a person whose entry has `subject: null`, `status: "pending"`, or a
`role` ranked below the one it wants (`viewer` ranks below `writer`, `writer` below
`admin`), and leaves the rest. Here it grants `bob@example.com` with `grants.create` and
leaves `alice` alone, so it neither writes her grant again nor meets 409
`GRANT_WOULD_DOWNGRADE` for an admin it meant to add as a viewer. `agent.grants.resolve([...])`
in the Python SDK sends the same call.

- **A spelling folds as `grants.list` folds a person's rows, and is answered as the gate
  reads them.** A login handle, a verified email of an active account and a person's
  verified alias fold onto that person, the one `grants.create` writes a grant to the
  spelling for and `grants.revoke` of the spelling reaches; anything else folds onto itself
  in any case. An unverified email or an alias not yet proved ties nothing: it is covered
  only by a row stored under it. Only the rows the gate reads answer for a person: a row
  stored under an address before the person proved it as an alias admits them and covers
  every spelling of theirs, unless the address has a letter beyond ASCII. Such a row
  admits nobody, so it covers no spelling of theirs, the address included, and the grant
  the program then makes to the address is written under the login handle.
- **An email two active accounts verify names neither**, so it is answered `null`. A row
  stored under such an email folds onto the account whose handle sorts first, as
  `grants.list` lists it, though the gate admits both accounts by it, so the other
  account's handle is answered `null` too. `grants.create` of the email writes the grant
  under one of the two handles and the next call answers the email `null` again, so a
  program that sends the email grants it again on every run. For such a person, send the
  login handle.
- **One entry per spelling sent**, in the order sent, a repeat answered each time.
  `subject` names the person's row as `grants.list` lists them; `role` is their highest
  active role there, or, with `status: "pending"`, the role a request not yet approved
  asks for. `subject: null`, with every other field but `asked` null, means no live row on
  the namespace that the gate reads covers the spelling.
- **The namespace's own grants.** The call reads the rows on the namespace named, as
  `grants.list` lists them, not a grant on a parent collection that reaches it.
- **1 to 500 spellings a call**, each at most 320 characters, read in statements that see a
  grant or an alias written a moment before through any server: under ClickHouse at most
  three (the verified aliases at the emails sent and at the addresses ever granted on the
  namespace, the admission of an alias found, and the namespace's grants folded), under
  the Postgres authority at most five (those, with the granted subjects and their
  accounts read apart). Send a longer list in batches.
- **It reaches no further than writing does.** The call needs the admin role on the
  namespace, as `grants.create` does, and a caller without it gets the refusal
  `grants.create` gets. A bot registered `--grants-only` may call it, as it calls
  `grants.list`, and `granted_by` names it by its `sa:` subject on the grants it gave. The
  answer names only the spellings sent and the subjects `grants.list` already lists on
  that namespace; a spelling with no live row there is `null` whatever account holds it,
  so the call is no directory of the org's accounts.
- **It tells an admin which member holds an address.** A namespace admin learns which
  listed member an email or a verified alias folds onto, for up to 500 spellings a call,
  so the call confirms that an address is a member's verified email or verified alias. A
  `null` for a member's own verified email tells them that a second active account in the
  org verifies it, or that the member's account is deactivated. Each answer writes an
  audit row, `grants.resolve`, holding the number of spellings asked and an HMAC of each
  distinct spelling, keyed by the root secret and bound to the org and the namespace; it
  holds no spelling and nothing of the answer
  ([audit](../features/observability/audit.md)). The ledger row such a call writes keeps
  nothing of the spellings; a row an earlier build wrote keeps its digest until ledger
  retention removes it. A reader of the audit row without the root secret can confirm a
  guessed address only by calling `grants.resolve` on that namespace, which takes the
  admin role there. Such an admin can tell which of the addresses they guess were asked
  about on the namespace, by whom and when, and each call that tests guesses writes an
  audit row of its own, which names that admin as its actor; an admin of another namespace
  gets other values from their own calls. `grants.list`, which a viewer may call, shows a
  member's alias address in `also` when a row is stored under it.
- **A failed read fails the call.** When the grants or the account directory cannot be
  read, the answer is 503 `BACKEND_UNAVAILABLE` with `reason: "grant_directory_unread"`
  and `retryable: true`. A ClickHouse that is unreachable answers 503
  `BACKEND_UNAVAILABLE` without that reason, one short of memory or of free connections
  503 `OVERLOADED` with a `Retry-After` header, and a read past its deadline 504
  `BACKEND_TIMEOUT`. None of them is a `null` for a person whose grants went unread:
  resend the call.

## One token for every use

![Settings → Tokens → New token: what it reads, where it saves, its name and expiry](../images/dashboard-new-token.png)

**Settings → Tokens → New token**, `loom token create` and `agent.account.create_token`
make the same token for an AI tool, an agent, a script or a CI job. One answer holds the
token, once, with the setup of every supported MCP client (`clients`) and where it saves
(`saves_to`); the same token also works as `LOOM_API_KEY`. Two choices shape it:

- **What it reads.** `namespaces: "*"` (the default) reads every namespace and repository
  the person belongs to, now and after they join more, at their sign-in's role (`writer`
  unless they are an org or platform admin), capped by their grant in each; it takes no
  `role`, so for a read-only token list the namespaces with `viewer`. A namespace named
  before `*` is where it saves, when it may write there; restricted namespaces it names
  are read too, each with a
  [grant of the token's own](#restricted-namespaces-classificationrestricted) capped at the
  person's own grant there (a namespace they hold none on is refused). A restricted
  repository brings its bound restricted tracker record, read-only. A list without `*`
  reads exactly those, in that order (the read priority), each at the role given there,
  never above the person's grant.
- **Where it saves.** A call that names no namespace lands, for a `*` token (or
  an `admin/token.mint` token whose `namespaces` start with one), in the namespace
  named before `*` when it is a memory namespace it may write (a collection there is
  a 422); otherwise it follows the namespace the person works in on the dashboard,
  as their own sign-in does, except that a collection picked there is skipped
  for the next memory namespace it may write, and a platform admin's pick of a
  namespace no live claim or active grant names is not saved server-side ([dashboard
  limits](../features/dashboard.md#limits)). A list token saves where the mint recorded
  it, in the token itself: `saves_to`, a memory namespace of the list it may write
  (anything else, such as a repository, a collection or a namespace it only reads, is
  a 422 naming it), else the first such namespace in the list's order, else nowhere by
  default: a call names where it saves (with no write role it only reads). So a token
  can search a shared namespace first and save to another; the coding-agent plugins'
  hooks save their captures there too, unless `LOOM_NAMESPACE` or `~/.loom/config.json`
  names another namespace or `LOOM_PROJECT_SCOPE=namespace` saves each project in a
  namespace of its name. Switching namespace on the
  dashboard never moves it. If the token may no longer write there, a call lands in the
  first memory namespace of its list it may write (never a collection), then, to read,
  in the recorded one or the first namespace of its list it may read, a collection only
  while it cannot write there; never in the person's dashboard pick. `saves_to` goes with
  a list only (`*` takes the namespace before it), and `loom token create --saves-to`
  sends whichever form the token takes. `loom mint-token --saves-to` signs the same
  claim under the same rules, checked against the namespaces and roles of that mint: it
  refuses, with the same message and without signing, a namespace the token does not list,
  only reads or that takes no memory, and one beside `*`. It reads the org's namespace
  directory for the kinds and refuses when that read fails; omitted, it signs no claim.
  A token minted from a list token saves where its parent does when it may write there.
  `service_accounts.create` answers with the namespace (`saves_to`); `admin/token.mint`
  answers the namespace the token names for its saves while it may write there, ""
  otherwise.

On the dashboard, _Everything you belong to_ reads no collection: a `*` claim names none,
and a delegated token reads a collection only when its claim lists it. _Only what you
choose_ lists three groups: **Namespaces**, **Collections** and **Repositories
(read-only)**. A collection is offered by its title and the collections it sits in
(`Documents › Papers`, its `col-…` name in its tooltip), and only where the person holds a
grant on it directly; one read through a parent, a group or everyone is not offered.
**Saves memories to** never lists a collection.

Blank names become `token-<day>-<hex>`. Every token the person made is listed with what it
reads and, when it records one, where it saves, and revoking it there ends it in every
tool at once; a collection there is named by its title.

### Toolset

The setups a new token comes with mount an MCP listing, its toolset
([choosing a toolset](../features/integrations/mcp-clients.md#choosing-a-toolset)). The
**Toolset** choice of the dialog that shows a new token, under **Connect**, sets it for the
setup shown, and `loom token create --toolset` and `create_token(toolset=...)` for the
answer's `mcp_url` and `clients`:

| Choice                             | `?toolset=`      | The client lists                                                                         |
| ---------------------------------- | ---------------- | ---------------------------------------------------------------------------------------- |
| Client default                     | none             | the `coding` tools in a coding agent, the server's default listing in any other client   |
| Read only (`context`)              | `context`        | `loom_search`, `loom_fetch`, `loom_query` and `loom_op`, which serve reads only over MCP |
| Memory and read (`core+context`)   | `core+context`   | the `core` memory tools beside the read tools                                            |
| Coding and read (`coding+context`) | `coding+context` | the `coding` tools beside the read tools                                                 |

A toolset is a setup, not a grant: it is not stored with the token, and the token's grants
are the same on any URL, so another choice never needs a new token. The dashboard keeps the
last choice for the next token and does not send it with the mint. A mint that names one
gets it back as `toolset`, in the spelling the listing uses (`Coding context` is
`coding+context`); a name that is no listing is a 422 and makes no token. A server a release
behind makes the token without it and answers no `toolset`: `loom token create` prints the
token, then `not applied by this server: toolset`, and exits 1, and the SDKs raise
`NotAppliedError` with the token in its `answer`. Add `?toolset=<name>` to that token's MCP
URL by hand.

The Claude Code plugin's step keeps the coding tools it is built for: it takes Client
default or Coding and read, and installs the plugin on the `coding` toolset under any other
choice, which still applies to the `claude mcp add` command below it.

## Delegated tokens

`service_accounts.create` (the dashboard's **New token** form, `loom token create`, the SDKs) and
`admin/token.mint` mint a token from the caller's own, through one policy (`server/auth/delegation.py`). The child gets
what was asked for, cut to what the caller's token allows and to the caller's live grants:

- the caller's org only (an org-wide `*` token names one);
- `viewer`, `writer` or `admin` only; `admin/token.mint` reads its `roles` and `ns_roles`
  as written and refuses any other spelling (another case, white space around the name)
  with 422, `VALIDATION_FAILED` for a `roles` entry and the list of failed checks for an
  `ns_roles` value; `org_admin` and `platform_admin` are never delegated;
- namespaces as written: an entry that is empty, blank, padded with white space or `-`
  names no namespace and is refused with 422 on every mint route, before a grant is
  read, as is an entry of `service_accounts.create` that is neither a name nor an
  object with a `namespace`. A mint route takes at most 500 namespaces
  (`admin/token.mint` in `namespaces`, in `ns_roles` and in the two together), and
  `admin/token.mint` at most three `roles` entries. `loom mint-token` trims each name
  and refuses `-` with exit 2;
- on each named namespace, at most the person's live grant; a namespace without one is
  refused (403 naming it). On a collection that grant is the one the person reads it by:
  their own, a group's or `everyone`'s, on the collection or on one above it, or a
  `public` grant on the collection itself at `viewer`. A per-namespace child of a sign-in
  token (or of a flat `loom mint-token` token) takes that grant, as the gate admits the
  token there on its grant alone. A flat child, a child of a delegated or per-namespace
  token, and a child on a restricted namespace also stay inside the caller's token role
  there;
- `*` only from a sign-in token or a delegated `*` token, and it means "wherever the person
  holds a grant", at the caller's token role; from a narrower token it becomes that token's
  own namespace list, at the lowest role the narrower token holds on it (a role per
  namespace needs a list). A namespace named beside `*` without a role does not lower that one
  role: the person's live grant caps every call there anyway;
- the caller's `read_scope`, `read_user_id` and `ns_write`, which binds the child's writes
  whatever its `ns_roles` say and never widens them: a child writes only inside its own
  namespaces too. A per-namespace child asking for `writer` or `admin` outside the
  caller's `ns_write` is refused from a delegated or per-namespace token, and minted on the
  person's grant from a primary token (only one minted through
  `mint_token(write_namespaces=…)` carries `ns_write`);
- a service-account token under its own `sa:` subject, saved to the caller's token list
  (`loom.service_accounts`), where it is revoked on its own;
- an expiry: `ttl_days`/`ttl_seconds`, 90 days when unset, `0` for never, and never past
  the caller's own token's `exp` (a longer TTL is clipped, and a token that expires cannot
  make one that never does), except from a sign-in session's hour-long token (`loom login`,
  dashboard SSO), whose children last what was asked;
- a name: unique in its org while its token lives (`409
TOKEN_NAME_TAKEN`, which does not say whose it is), free again once the token is revoked
  or has expired; names starting `agent · ` are agents' own, and a name holds no `:`;
- `parents` (every ancestor's token id, and the sign-in session of a third-party MCP
  client that minted it), `parent_subjects` (every ancestor's `sub`),
  `parent_iats` (every ancestor's `iat`) and `creator` (the person at the root). Over MCP
  a delegated token's sessions count toward the
  [share of the kept session agents](../reference/mcp.md#sessions-and-identity) of the
  root of its chain, the first of its `parent_subjects`: the person at the root of a
  token, or the workload trust of an agent. The agents of one workload trust keep one
  share between them in each server process, a sixty-fourth of the cap
  `LOOM_PROCESS_CACHE_ENTRIES` sets for `transport.mcp_agents`, and a session under an id
  the server assigned loses nothing.

On every request the gate rechecks a delegated token: the person's live grant must still
reach the role, inside the token's own claim (the token subject's own grants do not widen
it), and the person's account must still be active (a creator who owns namespaces, none of
them active any more, or who held grants and has none live, as after a claim release, stops
every token they delegated). An op with no namespace that writes needs the person to hold
that role on some namespace of the org. Revoking any ancestor's `jti` or `sub` (the
dashboard revokes a service account by its `sub`) or the person's `sub` kills the token, its
children and theirs. Tokens minted from a `loom login` or dashboard SSO session outlive its
logout and the end of the session for any other reason; they are revoked by subject or one
by one. Tokens a third-party MCP client's session minted end with that session. A revoke
with an issued-before cutoff judges each ancestor by its own `iat` and the person by the
root's, so a child minted after the cutoff from an older token dies with it; a delegated
token without aligned `parent_iats` is refused. `loom mint-token` signs with the key and is
not a delegation.

A delegated token is admitted by the person's grant, so that is the grant that matters:

- A namespace the token creates (`code.repo.add`, `code.repo.add_branch`,
  `tracker.source.add`, `namespace.register`, a snapshot restore) gets its first admin
  grant for the person, as if the person had created it. A snapshot restore into a
  namespace that exists writes that grant again.
- A collection the token creates keeps the grant for the token. The token reaches a
  collection only where its claim names it, which no token minted before the collection
  does.
- The token's own grant counts on a restricted namespace, beside the person's grant and a
  claim naming the namespace, and on a collection. On a restricted namespace the token's
  own role counts as `writer` at most, whatever its claim says, so a delegated token never
  administers one, even where the person does. Elsewhere a join or request of its own
  admits nothing, so where the token cannot read, the Repositories page offers it none
  and says the account that created it joins.
- `code.repo.add`, `code.repo.add_branch` and `tracker.source.add` register a
  soft-deleted name again for the token where the token's own admin check passes: the
  person administers it and the token's claim reaches admin there, and on a restricted
  name the token also holds an admin grant of its own and a claim naming it.

### Captured credentials

`service_accounts.create` with `capture_origin` (`claude-code` or `codex`; the **Credential
type** of the dashboard's **New token** form) mints a service-account token whose
writes are stamped as that integration's captures, for the namespace's
[captured conflict policy](../features/memory/conflicts-and-refusal.md#the-conflict-resolver).
It names one namespace with the `writer` role, the caller administers that namespace, the
server requires sign-in, and a captured token cannot issue another; a token it delegates
carries no origin. A token whose `capture_origin` claim names another integration, or that
is not a service account's, is refused.

### My coding agent token

A **My coding agent** token acts as you, for your own coding agent on any machine: its
sessions count as yours, as when you sign in, and it reads mirrored documents as you
([reader identity](#personal-agent-reader-identity)). Make one from **Settings → Tokens**
(the **Credential type** of the **New token** form), with `loom token create --personal`
after `loom login`, or with `create_token(personal=True)` on the session `loom.login()`
stores. A token from `LOOM_API_KEY`, a file or a `/me#token=` link cannot make one.

By default it reads what you read. With no namespaces named, or `*` among them (the
dashboard's **Everything you belong to**), it covers every namespace you hold a grant
on, now and later, at your sign-in's role (`writer` unless you are an org or platform
admin), capped by your grant in each: it reads where you read and writes where you
write, and the server rechecks your live grant on every request, so a grant you lose
ends its reach there and one you gain extends it. It also searches your [connected
accounts](../architecture/document-sources.md#connected-accounts) live as you, and reads
the live sources that read upstream as a person ([whom a leg runs
as](../architecture/live-broker.md#whom-a-leg-runs-as)). Your sign-in session alone
reads your own MCP worker sources live and their copies, and sees the owner-only details
of your sources in `knowledge.source.list` and `knowledge.source.inspect`. Narrow it as
any token: name namespaces and a role for each, set an expiry, and turn off **Search my
connected accounts live** (`--no-live-accounts`, `live_accounts: false`). A token minted
with live accounts off, or by a server that does not sign the claim, reads no connected
account live. When it was asked on, the default, a server a release behind answers no
`live_accounts`: the dashboard says so beside the new token,
`loom token create --personal` prints the token, then
`not applied by this server: live_accounts`, and exits 1, and the SDKs raise
`NotAppliedError` with the token in its `answer`. The token list does not show which one
a token is: to change it, make a new token and revoke the old one.

Unless you are an org or platform admin, it administers nothing you did not name. To let
it manage a namespace's members, settings or erasure, name that namespace at `admin`
(**Only what you choose** in the dashboard, `--namespace-role app=admin` on the command
line), so a default token that leaks, or that a prompt injection steers, can neither
grant, delete nor erase.
An org or platform admin's sign-in gives a default token `admin`, which acts wherever
they hold an admin grant; name the namespaces and roles to keep it narrower.

An admin's limits still hold. A restricted namespace is read only when the token names it
and holds a grant there of its own, never above `writer`, and a collection only when its
claim names it ([delegated tokens](#delegated-tokens)). A Standard token from the same form
takes the same roles, and reads no connected account live.

Its code reads follow the rule of every [delegated token](#delegated-tokens): it reads
every repository the org may read, and any other repository you joined whatever
namespaces it lists. A restricted repository is read only when the token names it, as
every restricted namespace is.

```bash
loom login
loom token create --personal --toolset coding+context --namespace app --namespace app-notes
loom token create --personal --no-live-accounts
```

### Personal-agent reader identity

`POST /v1/me/personal_tokens.create` accepts the same token options as
`service_accounts.create`, from your primary first-party sign-in session alone: a single
sign-on sign-in of the dashboard, or `loom login`. A password sign-in to the dashboard is
refused (`reason: sign_in_required`): it is a one-year token with no sign-in session. A
dashboard signed in with a password, or opened with a token from a `/me#token=` link,
shows the **My coding agent** type disabled and says to sign in with single sign-on or run
`loom login`. It creates a token carrying `reads_as_creator: true`, and
`live_accounts: true` unless the body sends `live_accounts: false` (a value that is not a
Boolean is refused with 422), and lists it as `kind: personal_agent` in
`GET /v1/me/service_accounts`. Revoke it with
`POST /v1/me/service_accounts.revoke`, like your other tokens. Its namespace roles,
expiry, lineage and live grant checks follow [delegated tokens](#delegated-tokens).

The reader claim identifies the person whose verified identity a mirrored permission check
must resolve; it grants no namespace or document access by itself. General service-account
tokens carry no reader claim, even when their creator is a person, and
`service_accounts.create` ignores `live_accounts` in its body. A child token never
inherits either claim. The assistant can set them for one answer from a caller that
already reads as that person, `live_accounts` only when the caller carries it. Mirrored
source registration remains unavailable until its read and session protections are
complete.

## Let people join a namespace

A namespace's directory row (`namespace.register`) says who may join it:

| Field               | Values                                             |
| ------------------- | -------------------------------------------------- |
| `visibility`        | `private` (default) or `public`                    |
| `join_policy`       | `open`, `approval`, `closed`, or `inherit` (unset) |
| `requires_approval` | `true` / `false`                                   |

`inherit` resolves to `open` for a public namespace that does not require approval, and to
`approval` otherwise. `namespace.join` takes a `role` (default `viewer`, so a join that names
none is admitted at once on an open namespace; `writer` or `admin` is asked for by name) and
decides as below:

| Policy     | `viewer` join  | `writer` / `admin` join |
| ---------- | -------------- | ----------------------- |
| `open`     | active at once | pending                 |
| `approval` | pending        | pending                 |
| `closed`   | refused        | refused                 |

From a terminal, `loom namespace join <ns>` asks for `viewer` (granted at once on an open
namespace), and `--role writer` or `--role admin` asks for more; it prints the role you
hold and a request that waits, with the admins who can approve it.

A restricted namespace (by its directory row or, for a repository, its config) admits
nobody at once: unless its rule is `closed`, a join for more than a caller holds there
waits for an admin, as on `approval`. An org admin's own sign-in decides it on any
restricted namespace of its org, with no grant there
([what an org admin reaches](../architecture/security.md#what-an-org-admin-reaches)).
Anyone else decides it from a token the
[restricted gate](#restricted-namespaces-classificationrestricted) admits at `admin`: one
whose own role is `admin` or above and whose subject holds an admin grant there, such as
the sign-in of a platform admin who administers it, or a token an operator mints in that
admin's name (`loom mint-token --subject <admin> --org <org> --namespace-role <ns>=admin`).
A `writer` sign-in cannot, and neither can a [delegated token](#delegated-tokens) (one
with a creator: from `loom token create`, the dashboard or `admin/token.mint`, or a bot's
under a consent or a [group consent](#group-consent-by-an-org-admin)), whose own role
counts as `writer` at most there whatever its claim or the bot's roles say. So an admin of
a restricted namespace who is no org admin asks any org admin of the org, or an operator, to
decide its requests. The join's answer still names the namespace's admins by grant
(`pending_admins`) and, when the server sends mail, emails them, saying that only a token
whose own role there is admin decides the request. To a caller with no grant or request
there the namespace answers as for an absent name, except a repository (a `code` directory
row) whose rule resolves to `approval`, which takes their request.

A request waits for an admin of the namespace: `grants.pending_for_me` lists it to each of
them on a token `grants.approve` admits there (not on a token whose role map does not name
the namespace at admin, on a service account's token whose creator is not an admin there,
or, on a restricted namespace, on a token whose own role is below admin, such as a
`writer` sign-in or any delegated token), the dashboard's pending-approvals bell shows it,
and, when the server sends mail, the first four are emailed. From a terminal,
`loom namespace requests` lists the requests you may decide,
`loom namespace approve <ns> <subject>` approves one (`--role` gives another role) and
`loom namespace deny <ns> <subject>` denies one; `loom worklist` ends with how many wait.
A namespace can have no admin: one registered by its first write (a harness or bot writing
to a new name), or one whose last admin's grants were revoked when their account was
erased. A request there waits on the org's admins instead, who can adopt the namespace
(`POST /v1/admin/namespace.adopt`): `grants.pending_for_me` lists it, marked
`has_admin: false`, to a caller holding `admin` or above in the org (a flat `admin` token
whose claim covers the namespace, `org_admin`, or `platform_admin`), on a token with no
per-namespace roles, whom the gate admits as an admin of that namespace, and their
`grants.approve` decides it. An org admin's own token decides it on every namespace of
its org, restricted ones and repositories included, and a platform admin's on every org's
but a restricted one or a repository. Nobody is emailed: `org_admin` is a token's role,
not an account with an address.

`namespace.leave`, `namespace.cancel_request`, `namespace.browse` and `namespace.list_mine`
complete the self-service surface.

`namespace.join`, `namespace.leave` and `namespace.cancel_request` act on the caller's rows
under any of their spellings: the login handle and the verified emails tied to it, matched
in any case, as the gate matches them. A join decides over all of them, so asking for a
role held, or for one already requested under another spelling while that join still
waits, changes nothing. Otherwise it writes over one of those rows instead of filing a
second one: a row that already holds a request, which the new request replaces, then the
highest active grant, then a row spelled as the caller. A leave revokes each active grant,
leaving a request with no grant beside it, and is refused before any write when those
grants are every admin grant on the namespace; a cancel clears the request on each row
that holds one.

**Code namespaces** (`kind=code`, one per indexed repository and branch) have readers
(`viewer`) and maintainers (`admin`). `visibility=public` makes one joinable, not readable:
reading needs a grant or a token that names it.

- `LOOM_CODE_ORG_READABLE=true` (or `"org_readable": true` on an entry of
  `LOOM_CODE_REPOS_JSON`) lets every authenticated principal of the org read every code
  namespace with the token it holds.
- Refreshing (`writer`) and administering (`admin`) always come from grants.
- An unowned code namespace is adopted with `POST /v1/admin/namespace.adopt` (or
  `loom namespaces-adopt`); a restricted one only by an org admin of the org (below).

See [code index repositories](../features/code-index/repositories.md).

## Restricted namespaces (`classification=restricted`)

Everything above widens access. `classification` narrows it: a namespace whose
`loom.namespaces.classification` is `restricted`, or whose `LOOM_CODE_REPOS_JSON` entry says
`"classification": "restricted"` (either input restricts), switches every default off. A
read or write passes only when **all** hold:

1. the token belongs to the namespace's org (`org="*"` does not count);
2. the token names the namespace literally, in `namespaces` or `ns_roles`
   (`namespaces=["*"]` does not count), or is your own sign-in (the dashboard's,
   `loom login`'s or an MCP client's you signed in to), which counts as naming every
   restricted namespace of its org: a grant you get after signing in reaches from that
   sign-in at once in the server process that made it and within
   `LOOM_ACL_WATERMARK_POLL_SECONDS` (1 s) in every other process;
3. the token's own role there reaches the op's role, a
   [delegated token](#delegated-tokens)'s (one with a creator) counting as `writer` at
   most, so only a token with no creator, such as an org or platform admin's sign-in or a
   token an operator mints, administers a restricted namespace;
4. a live **direct** grant for the token's own subject reaches it (a service account does
   not inherit its creator's grant).

A token that wields `platform_admin`
([who wields platform_admin](../architecture/security.md#who-wields-platform_admin)) can
read every registered repository, including restricted entries. This authority remains
subject to deployment tenancy, token validity, classification availability and
`LOOM_RESTRICTED_SERVE`. It does not extend to writes or restricted namespaces that are
not repositories
([repository read authority](../architecture/security.md#restricted-namespaces)).
No org-readable rule, `visibility=public` or `org_admin` opens it to a read. A token
whose claim does not cover the namespace is refused in the words a name that does not
exist gets, so the refusal does not reveal whether the namespace exists; one whose claim
covers it, and a sign-in of a person who holds a grant there, gets the generic "cannot
access" message, and an org admin's own token of the org that message and how to grant
itself a role there
([restricted namespaces](../architecture/security.md#restricted-namespaces)). If the
classification cannot be read, access is denied.

- Search fan-out, context packs, org-wide rollups and the platform-admin diagnostics
  that name a namespace, an agent or a request (`/v1/admin/events.tail`,
  `budget.violations`, `consumers`, and `fleet.cost` grouped by namespace or agent) skip
  the restricted namespaces the caller cannot read. `admin.users` lists no grant, request or owner of a restricted
  namespace the caller cannot read, and answers a call that names one as a call that
  names a namespace with no members. Every call runs the listing again, a call repeated
  with one idempotency key included, so each call that names one the caller can read
  writes its audit row. When the restricted set cannot be read it lists no user, and
  `degraded` names `identity: restricted_unread`. `namespace.list` leaves out each
  restricted namespace the caller cannot read; when the restricted set cannot be read it
  lists no namespace, and `degraded` names `identity: restricted_unread`.
  `code.repos` returns readable metadata only when its authorization
  gate admits the repository. It can also return permitted join, access-request or adoption
  metadata with `readable: false`, and one for each repository with an active directory
  row where the caller holds a grant or request; those rows omit populated index counts
  and watermarks and do not authorize code reads. Other inaccessible entries are omitted.
  See [repository listing and access](../features/code-index/repositories.md#who-can-read).
- Each request admitted to the restricted namespace it names writes a
  `namespace.restricted_access` audit row before the answer
  (`LOOM_RESTRICTED_AUDIT_INLINE=false` writes it beside the request instead,
  which a killed process can lose). A [delegated](#delegated-tokens) mint
  (`POST /v1/admin/token.mint`, `POST /v1/me/service_accounts.create`) writes one
  for each restricted namespace whose direct grant it writes for the new token,
  with the minter as actor and the token's subject as `granted_to`.
  An inbox watch writes one for the inbox's owner namespace, and the MCP primer
  (audit `op` `mcp.primer`) for the default namespace whose profile it renders. A call
  addressed by a row's id writes one for the namespace that holds the row, once its
  handler has admitted the caller there and before the answer: `memory.get_by_id`,
  `memory.update_by_id`, `memory.verify` and `memory.apply_everywhere` by id,
  `memory.redact`, `decision.review`, `blacklist.remove` of a namespace's pattern, and
  `erasure.status` of the erasure of a namespace or of a session. `memory.copy_to`,
  `memory.cross_promote` and `code.draft_doc` write one for the namespace they write
  to, and `blacklist.sweep` with a namespace's pattern one for the pattern's namespace
  where the call names another. Of the ops whose
  namespace only their handler checks, `memory.verify` by key, `audit.list`,
  `extraction_policy.get` by an admin of the namespace and `namespace.register` of a
  namespace that is registered write one for the namespace they name, and `code.why`,
  `code.catch_up` and `code.draft_targets` for the code namespace they read. Such a call
  writes one row for each of these
  namespaces it was admitted on, never two for one, and one answered as for an id no
  namespace holds writes none. A call its handler admitted there writes the row whether
  it is then served, fails, or is refused by a [history policy](#add-history-policy)
  rule of that namespace, as a call does that names a namespace the role gate checks.
  The rules of a namespace the role gate does not check judge a call only once its
  handler's check has admitted the caller there: `memory.verify` by key, `audit.list`,
  `extraction_policy.get`, `namespace.register`, `code.why`, `code.catch_up`,
  `code.draft_targets` and `code.draft_doc` that such a rule refuses write the row, as a
  call by a row's id does, and one its handler does
  not admit is judged by no rule and writes none. A call by a row's id answered from a
  stored idempotent result writes the row for the namespace that result records, once
  the caller holds the op's role there; one the namespace does not admit runs its
  handler, as a call sent with no key does. `memory.verify` by key answered from a
  stored result writes the row as a call by a row's id does. A stored result of any
  other op, `blacklist.sweep` with a pattern of another namespace included, runs no
  handler and writes none from a handler's check. It is served while the caller holds
  each role its handler was admitted at on a namespace, the pattern's namespace of that
  sweep included; a caller who lost one has the call run, and its handler answers.
  Code search traces keep only the query digest.
- A restricted namespace cannot be made public; its directory row changes only for a caller
  who passes the four checks at `admin`.
- `POST /v1/admin/token.mint`, like every [delegated](#delegated-tokens) mint, names a
  restricted namespace only for a caller holding a grant there at or above the requested
  role (pass `ns_roles` for per-namespace roles).
- An org admin's own token administers access on a restricted namespace of its org as on
  every other: `grants.create`, `grants.revoke` and the other grant ops pass the gate,
  each writing its `namespace.restricted_access` row, and so do
  `POST /v1/admin/namespace.adopt` and `POST /v1/admin/claim_release`. An invitation link
  to an address no account holds still stands on its maker's own admin grant there, so an
  org admin grants itself admin before it makes one. Reading still takes a grant: an org
  admin gives itself one with `grants.create`, and its sign-in reaches the namespace from
  then on. Its refusal of a read names that way in
  ([what an org admin reaches](../architecture/security.md#what-an-org-admin-reaches)).
- `POST /v1/admin/namespace.adopt` and `POST /v1/admin/claim_release` answer anyone else
  `NAMESPACE_NOT_FOUND` on a restricted namespace the restricted gate refuses them at admin
  (a token naming it and a direct admin grant). Adopting a name with no directory row, or
  one whose classification cannot be read, gets the same answer.
- `grants.pending_for_me` lists a request on a restricted namespace with no admin to an
  org admin of the org alone, who decides it or adopts the namespace
  ([let people join](#let-people-join-a-namespace)).
- A [bot](../operations/sso.md#bots-and-ci) can be registered with a role on a restricted
  namespace. Its token then names the namespace, and reads or writes there only while the
  token's own subject (`sa:<name>`, or `sa:<name>:<agent>` for an agent of a trust) holds a
  live direct grant that reaches the op's role; on a restricted repository a member also
  writes its own team rows with a viewer grant
  ([restricted namespaces](../architecture/security.md#restricted-namespaces)). The bot
  listing shows every registered role of a listed bot, this one included, and no grant:
  unlike the memberships `admin.users` leaves out, a registration is the operator's
  configuration and admits no bot there by itself. `/v1/admin/bots.list` lists a platform
  admin the bots of the orgs that admit it, and `loom bot list` an operator on the host
  the bots of every org. An org admin's `/v1/admin/bots.list` lists its own org's bots
  with each role, mapping and use cut to its view, so a restricted namespace it cannot
  read is not named; the dashboard reads a bot's delegations from `delegation.list`
  (scope `org`), cut the same way.
- `LOOM_RESTRICTED_SERVE=false` refuses every restricted read while ingest continues.

> **Warning:** `loom mint-token` signs locally and is not checked against grants. Whoever
> holds the signing key can mint any token. Restricted access normally also requires a
> live direct grant. A token that wields `platform_admin`
> ([who wields platform_admin](../architecture/security.md#who-wields-platform_admin)) may
> view registered repositories without namespace claims or grants; direct grants do not
> limit that repository-viewer authority. Protect the signing key.

**To give an ordinary namespace reader access, do both:** a direct grant on the subject,
and a token that names the namespace.

```bash
# as an admin of the namespace
curl -s "$LOOM_BASE_URL/v1/grants.create" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"org":"acme","namespace":"incidents-private","subject":"sa:triage","role":"viewer"}'
# as the operator
loom mint-token --subject sa:triage --org acme --namespaces team-shared,incidents-private \
  --roles viewer --ttl-days 30
```

A person who holds a direct grant can also add the namespace to a token minted from the
dashboard: the mint names it in the claim and writes a direct grant for the token's own
`sa:` subject (`viewer` on a repository index, else the token's role capped at `writer`).
That grant is revoked with the token, and when the person's own grant is revoked.

### Restrict a namespace

A repository's namespace is restricted with `code.repo.set_access`, and a tracker
namespace by its tracker source's namespace mapping. Any other registered namespace is
restricted with `namespace.register`'s `classification: "restricted"`, which the CLI
sends:

```bash
loom namespace set research classification=restricted          # what changes; sends nothing
loom namespace set research classification=restricted --apply  # asks you to type the name
```

- Only a person sends it, over HTTP, on a server that requires sign-in: an agent token, a
  bot and MCP are refused. The person's token names the namespace, and the person holds a
  live direct admin grant there of their own, so they still pass the four checks above
  once it is restricted; otherwise the call is refused with `restrict_would_lock_out` and
  nothing changes.
- The row becomes `private`, and its join policy `approval` unless it is `closed` or
  `approval`. The change writes a `namespace.classification` audit row naming the person.
- After it, grants that are not direct (a group's or one a service account inherits),
  tokens whose namespace claim is `*`, and org-readable rules stop reaching the namespace:
  at once on the server process that made the change, and on the others within 30 s, when
  they next read the org's classifications. A process that cannot read them, or whose read
  takes longer than 5 s, keeps the ones it last read for up to
  `LOOM_JWT_REVOCATION_MAX_STALE_SECONDS` (600 s by default). Past that, until a read
  succeeds, it refuses every call on a namespace of the org that the restricted check
  decides (any but a collection), a direct grant's holder included.
  The dry run counts the people who hold a direct grant there.
- Nothing returns a namespace to standard. A person who loses access asks an admin of the
  namespace who holds a direct grant for a direct grant of their own, then uses a token
  that names the namespace. Content that the whole org must read goes to another
  namespace.

## Add history policy

Enforcement is off unless `LOOM_POLICY_MODE` turns it on. `policy.set`, `policy.delete` and
`policy.decisions` are served over HTTP and the SDKs, not over MCP.

A policy rule restricts what a caller may do based on its own recent history in
`loom.agent_events`, evaluated at call time after the role check. Rules are per
`(org, namespace)` and can only take permission away. They judge a call addressed by a
row's id, a copy into the namespace, `blacklist.sweep` with a pattern of the namespace,
`code.draft_doc` into the namespace, and `code.why`,
`code.catch_up` and `code.draft_targets` of a repository whose trunk the namespace is, as
they judge a call that names the namespace: once the handler has found the row and
admitted the caller on its namespace
([history policies](../features/tasks-and-decisions.md#history-policies)).

- `effect: "forbid"` denies when the condition holds (`count_within 1h memory.set gte 200`
  is a durable, cross-replica per-agent rate limit).
- `effect: "require"` denies when it does not hold (`formerly within 1h memory.get` before
  a `memory.delete`; `args_equal: {"memory_key": "$args.memory_key"}` requires the same
  key, and `out_<field>` names what an earlier call returned). A call that touched a
  labelled row, or, in an org that may hold one, a keyed call refused before its key's
  store answered (by a check of its arguments too), keeps no arguments in the ledger, so
  while one sits in the window such a leaf is unknown for every key where that call could
  change its verdict (a `formerly` with no matching call, a count it could carry past the
  bound, any `not_since`), and an enforcing rule refuses with
  `errors: ["protected history unavailable"]`; `success: true` leaves refused calls out
  ([the request ledger of labelled
  rows](../architecture/labels.md#the-request-ledger-of-labelled-rows)).

Leaves are `formerly`, `count_within`, `not_since` and `breadth_within` (how many distinct
memory keys the verified subject was shown in the window, as a `value` or a `fraction` of
the namespace), combined with `all`, `any` and `not`. A `formerly`, `count_within` or
`not_since` leaf reads only the caller's own events, keyed by `agent` (default), `session`
or `user`: the events recorded under the agent (and user or session) the call sends, or
the user a token is pinned to, for every op, so send the same `agent` on the calls a rule
relates; over MCP, on a connection that has identity defaults, a call that names no agent
is recorded under the agent of its connection, whatever the op
([sessions and identity](../reference/mcp.md#sessions-and-identity)). A `breadth_within`
leaf keyed by `agent`, `session` or `user` is unknown while a
call that read a per-reader mirror of a connected source sits in its window under the
agent (user, session) the judged call is recorded under or the one its exposure rows
carry: an enforcing rule then refuses the call, a read included, with
`errors: ["protected history unavailable"]`. Windows are `<n>s|m|h|d`, capped by
`LOOM_POLICY_MAX_WINDOW_SECONDS` (default one day).

| `LOOM_POLICY_MODE` | Effect                                                                                     |
| ------------------ | ------------------------------------------------------------------------------------------ |
| `off` (default)    | No rule is evaluated and nothing is recorded, whatever a rule's own `mode` says.           |
| `shadow`           | Each decision is recorded in `loom.policy_decisions`; nothing is blocked.                  |
| `enforce`          | A denial answers 403 `POLICY_FORBIDDEN` with `decision`, `determining_rules` and `errors`. |

Under `shadow` or `enforce`, a rule's own `mode` (`inherit`, `shadow`, `enforce`) overrides
the deployment's. Under enforcement, a rule that cannot be evaluated denies a write and allows
a read. Start in `shadow`, read `policy.decisions`, then enforce.

```bash
curl -s "$LOOM_BASE_URL/v1/policy.set" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -d '{
  "org": "acme", "namespace": "team", "policy_id": "get-before-delete", "effect": "require",
  "actions": ["memory.delete"],
  "condition": {"op": "formerly", "within": "1h", "operation": "memory.get",
                "args_equal": {"memory_key": "$args.memory_key"}}}'
```

`policy.check` evaluates a hypothetical call without blocking (any role); `policy.list`,
`policy.delete` and `policy.decisions` complete the surface. `policy.set` and
`policy.delete` need `admin`, are audited, and report `widening` when a change loosens a
rule (which also writes a `policy.widened` audit row).

## Pick an identity mode, gateway or IdP

`LOOM_IDENTITY_PROVIDER` (`single-user`, `trust-network` or `gateway`) picks how people get
tokens; unset, it is inferred from `LOOM_AUTH_REQUIRED` and `LOOM_SELF_SIGNUP` at boot. The
modes are described in
[identities and namespaces](../concepts/identities-and-namespaces.md) and their settings in
[deployment](../operations/deployment.md#identity-modes).

**People through an IdP.** [Single sign-on](../operations/sso.md) has the setup.
`LOOM_OAUTH_ENABLED=true` serves an OAuth 2.1 authorization
server for MCP one-click connect (`/.well-known` discovery, `/oauth/{register,authorize,token}`;
`LOOM_OAUTH_ISSUER` is the public base URL). `LOOM_OAUTH_LOGIN_PROVIDER=oidc` sends the
sign-in to an external IdP (`LOOM_OIDC_ISSUER`, `LOOM_OIDC_CLIENT_ID`,
`LOOM_OIDC_CLIENT_SECRET`); Loom maps the verified email to an account and still mints its
own token. `LOOM_OIDC_JIT_PROVISION=true` creates a personal namespace in `LOOM_OIDC_JIT_ORG`
for a first sign-in with no account (`LOOM_OIDC_JIT_EMAIL_DOMAINS` restricts it); off, such
a sign-in is refused. A person who has an active account in that org, whatever its name, is
signed in to it and never given another. JIT never takes a name that is taken or in use
([what a new name may claim](../architecture/security.md#what-a-new-name-may-claim)): the
person gets the next free one, `<name>-2` and on, then a random suffix. Two first sign-ins
of one person at the same moment are kept to one account on one server; on two servers, with
every predictable name taken, each may pick a different random name, and an operator
releases the extra one.

To offboard a JIT user, revoke their subject in its org
(`loom revoke-token --subject <namespace> --org <org>`) and delete their account: JIT
refuses while any inactive account in the org still naming their email is revoked
outright. Deleting alone is not offboarding (its owner can do it), and removing the
domain from `LOOM_OIDC_JIT_EMAIL_DOMAINS` stops only new accounts from it, not the
sign-in of an account that exists; removing the person at the IdP stops both. A
revocation of a subject has no undo and lasts ten years: to let an offboarded person back
in, `loom claim-release` the revoked account, which clears its contact so it names no
one. That is also what a release does to an offboarded account tidied up later: it lets
the person sign up again, under a new subject.

**An aggregator acting for its users.** A subject listed in `LOOM_TRUSTED_CALLERS` may send
`X-Loom-On-Behalf-Of: <subject>`: the call runs as that subject and every ledger row records
the real caller in `impersonated_by`. A subject spelled like a grant principal (`user:`,
`group:`, `agent:`, `everyone`, in any case, bare or after a `/`) is refused: end users are
signed in by their own issuer. So is the reserved subject `public`, under which no grant
is written but a collection's confirmed
[public grant](../features/namespaces-and-sharing.md#public-grants). So is one spelled
`unmapped:`, which
[a read receipt](../architecture/read-receipts.md#an-unmapped-person) keeps for a person
with no Loom account. `-` is refused too (403): it stands for no caller, and a
call that names it is not run as the trusted caller itself. A grant principal's spelling
is no directory address either, nor is a service account's subject (`sa:`, in any case):
`loom sso link` refuses it (422), and a sign-in whose provider sends it has no verified
email. A subject revoked outright in the org a call acts in
(`loom revoke-token --subject <it> --org <org>`) or deprovisioned through SCIM is not acted
for (403), nor is a bot that `loom bot disable` has disabled, or one of its agents
(`sa:<bot>`, `sa:<bot>:<agent>`): a disable leaves the agents' grants and ends the bot's
tokens with a cutoff. Revoking a bot outright refuses acting for its agents too. Any other
`sa:` subject (a dashboard token's, an agent sign-up token's, or one `loom mint-token`
minted) is never acted for: it is a token's own subject, and its grants must not outlive the
token. A token minted under a subject without `sa:`
(`loom mint-token --subject support-bot`) reads to the server like a person's, so a trusted
caller may act for it until `loom revoke-token --subject support-bot --org <org>` revokes it
outright there. Mint a token that holds direct grants under an `sa:` name that no bot holds
and that has no `:` in it, since a bot's subject and its agents' (`sa:<bot>:<agent>`) are
acted for while the bot is active. A cutoff (`--issued-before`) ends a subject's own tokens
but not a trusted caller's calls for a subject it still acts for (a person, an active bot or
one of its agents). Empty disables the header. With self-signup open, act for email subjects
(a sign-up name cannot spell one) or grant each handle in `LOOM_SELF_SIGNUP_ORG` before
acting for it: a handle nothing reserves there is open to sign-up, and acting for it from a
service account or another org grants nothing there.

## Bot flags

A [bot](../operations/sso.md#bots-and-ci) can be registered with a flag that narrows
every token it gets, at `loom bot create` or `/v1/admin/bots.create`:

| Flag                             | API field                             | What the bot's token may do                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| -------------------------------- | ------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--read-only`                    | `read_only`                           | Hold every role at viewer on each namespace it is registered on, whatever role the registration names: every call that needs writer or above is refused, a repository member's own team-rule write included. A call open to a viewer that records something, such as a seen-marker or a removal request, is still served.                                                                                                                                                                                                                                                                                                 |
| `--grants-only [viewer\|writer]` | `grants_only`, `grants_only_max_role` | Call `grants.list`, `grants.resolve`, `grants.create` and `grants.revoke` and nothing else. It grants and revokes for persons only (an account or `user:<id>`), at most the role named (default `viewer`), and never takes or lowers a wider grant. Its op calls that answer content (a write such as `memory.set` included) are answered as for a namespace that does not exist, but the person erasure's preview and export; those, every other op and every route outside the op endpoint, the download and the watch stream among them, are refused 403 `grants_only`. `/v1/whoami` and `/v1/health` stay open to it. |
| `--acting-for strict`            | `acting_for: strict`                  | Act for a person only within what that person may read (below). The default is `attribution`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `--require-audience`             | `require_audience`                    | Name who will read the answer on every call that answers content (a write such as `memory.set` included), by the `audience` argument, the `X-Loom-Audience` header or a token bound to an audience ([reading for an audience](./audience-scoped-retrieval.md)). One that names none is refused 400 `audience_required`, and the watch stream, which takes no audience, 403 `audience_unsupported`; a bot that is grants-only too is refused as grants-only first on both.                                                                                                                                                 |

A bot is read-only or grants-only, not both, and a platform-admin bot takes none of them.
A grants-only bot reads no content, so it cannot also read as consenting people
(`--delegation consented`, [below](#letting-a-bot-read-as-a-person)).
The flags are set only once every replica enforces them: until then `ops.capabilities`
and `/v1/whoami` report `bot_flags: pending`, and a registration that sets one is refused
(422, or exit 2 from the CLI) naming the migration every replica must run.
`--require-audience` waits for a later migration of its own, named the same way. The bot's flags
show in `loom bot list`, `/v1/admin/bots.list` and the bot's own `/v1/whoami`.

A bot can also be registered with audience groups, `--audience-groups <group>`
(`audience_groups`), repeatable, up to 64 `group:<id>` principals: the groups whose members
it may check with its own token (`identity.members_in`,
[choosing an audience](./audience-scoped-retrieval.md#choosing-an-audience)). They narrow
nothing and are never in a token: each call reads them from the bot's row, so a
registration that sets them waits for no migration. Neither a platform-admin bot nor an
`--agent-claim` trust takes audience groups.

A change of flags is a replace (`--replace`, `replace: true`), which ends the bot's earlier
tokens, its delegation tokens included. A replace names every flag the bot keeps: one that
leaves out a flag or attribute the bot carries is refused, naming each as its option is
spelled, unless it sends `--clear-flags` (`clear_flags: true`) to drop them.

A bot also carries identity labels (`--reads-as LABEL`, repeatable, at most 16;
`reads_as` on the route): lower-case letters, digits, `.`, `_` or `-`, at most 64
characters, each named once. A label grants nothing by itself. A namespace administrator
maps it, on a mirrored source, to principals that source's lists name, and the bot's own
token then reads that source's copies those principals may read
([read mirrored documents](headless-bots.md#5-read-mirrored-documents)). The labels live
on the bot's row, never in its token, and show in `loom bot list` and
`/v1/admin/bots.list`; changing them is a replace like any flag's.

### Acting for a person: attribution or strict

A trusted caller acts for a person with `X-Loom-On-Behalf-Of` (see the aggregator above).
By default that is attribution, not delegation: the call runs as the person and the ledger
records the caller in `impersonated_by`, but it reaches what the caller's own token
reaches. A bot registered `--acting-for strict` acts for a person as a token that person
delegated: each call needs both the bot's role and the person's live grant on the
namespace, so the bot reads only what that person may read, within its own roles, and a
revoked grant ends it at the next grant read. The one exception is a code repository open
to the whole org: inside the bot's roles, its read needs no grant, as for anyone in the
org. A namespace outside either answers as one that does not exist, with no hint about
joining it, and mirrored sources read as for no one. `/v1/whoami` with the header, or
`loom whoami --on-behalf-of <subject>` with the bot's token, reports `act` (the bot),
`acting_for_mode` (`attribution` or `strict`) and `ceiling`, the roles that bound every
call, and `holds_own_grant`: whether the person holds a grant of their own (not through a
group, `everyone` or a public grant) of at least viewer on a namespace of the caller's
token, or on a collection above one; null when a read it needs fails. It names none of
the person's groups or grants. A trusted caller also gets `acted_for_active`, whether a
call for the person passes the acted-for check (false once they are revoked or
deprovisioned; 503 when the check cannot be read), and with `?ceiling_access=true`,
`ceiling_access`: for each namespace of its own roles that it may read, whether it is open
to everyone and whether a person or a group holds a grant there
([chat app identity](../architecture/security.md#chat-app-identity)).
A strict bot must also be listed in `LOOM_TRUSTED_CALLERS` to act for anyone; `loom bot
create` warns when it is not.

## Act for a service's end users

A service in front of Loom, whose users have no Loom account, signs a short-lived RS256
token per request for the user it serves. Register it in `LOOM_JWT_END_USER_ISSUERS_JSON`,
under its issuer: the orgs it may sign for (exact names or `prefix*`, never `*`) and where
its keys come from, a `jwks_url` (https, fetched at first use and again past
`LOOM_JWT_END_USER_JWKS_REFRESH_SECONDS`) or `keys` by `kid`:

```bash
LOOM_JWT_END_USER_ISSUERS_JSON='{"chat-app": {"orgs": ["acme", "team-*"], "jwks_url": "https://chat.example.com/.well-known/jwks.json"}}'
# or, with the public keys inline:
LOOM_JWT_END_USER_ISSUERS_JSON='{"chat-app": {"orgs": ["acme"], "keys": {"chat-1": "-----BEGIN PUBLIC KEY-----\n…"}}}'
```

The service then signs, for each call, a token with `kid` in its header, `iss` its
issuer, `aud` Loom's audience (`LOOM_JWT_AUDIENCE`), `sub: user:<id>`, `org`, a fresh
`jti`, `iat` and an `exp` at most `LOOM_JWT_END_USER_MAX_TTL_SECONDS` (5 min) later, and
`agent: agent:<id>` when the call runs inside one of its agents:

```bash
curl -s "$LOOM_BASE_URL/v1/knowledge.search" -H "Authorization: Bearer $END_USER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"org": "acme", "namespace": "@me", "query": "renewal clause"}'
```

- The request runs as `user:u-42` alone, in the token's org: an org member with no claim,
  reads pinned to that user's rows, reaching what grants give `user:u-42`, the groups that
  list it, the agent the token names, and `everyone`. A token with any other claim
  (namespaces, roles, a read scope, or an actor: RFC 8693's `act`, or `delegation_id`), an
  org its issuer does not list, no `jti` or a longer life is refused, and the key verifies
  its own issuer's end-user tokens and nothing else. A token exchanged at the service's
  identity provider for another party carries `act`; Loom would serve it as the user's
  own, past any bound on that party, so it refuses it.
  Until an issuer's JWKS is first fetched, its tokens are answered 503 (retry). MCP,
  `/v1/me/*` and the admin routes refuse an end-user token.
- Grants name these principals as subjects: `grants.create` with `subject: "user:u-42"`,
  `"group:finance"`, `"agent:helper"` or `"everyone"`. Groups, agents and `everyone` hold
  grants on collections only.
- Groups are pushed with a token of the org's admin to SCIM `/scim/v2/Groups` (create,
  replace, patch members, delete); a member is a user id. A removed member loses the
  group's grants within `LOOM_ACL_WATERMARK_POLL_SECONDS`.
- Ids are lowercase letters, digits and `._@-`. `namespace: "@me"` is the user's personal
  collection: only they reach it, and it takes no grant.
- Of the ops that name no namespace, an end user may call `collection.create`,
  `collection.list`, `namespace.list_mine`, `grants.pending_for_me` and `mentor.guide`, but no directory
  self-service (`namespace.register`, `namespace.join`, `namespace.browse`).
- An agent's files: a collection granted to `agent:<id>`, searched with
  `knowledge.search` and `namespaces: ["<that collection>", "@me"]`, so the search reads
  those alone. A search that names neither `namespaces` nor `namespace_scope` reads its
  `namespace` alone (`this`) for an end user; `namespace_scope: "all_mine"` widens it to
  every collection the user reaches. A document's `agent`, `session_id` and
  `source_class` come back on each hit.
- To cut off one user, revoke their tokens and grants and take them out of their groups,
  or erase them (`erasure.request` with `scope_type: user_id`, which deletes their
  rows). An end user's tokens are revoked by subject under their org,
  `loom revoke-token --subject <org>/user:<id>`, since `user:<id>` names one person per
  org. Collections, their tree and the read cost are in
  [Sharing knowledge](../architecture/sharing.md).
- An end-user token reads everything its user reads. When a reply goes to more people
  than the user, name the collections each search may read:
  [Choose retrieval scope from the audience](audience-scoped-retrieval.md).

### An org's own issuer

Under the Postgres memory authority an org's admin registers the org's own end-user issuer
with `org.issuers.set`, with no deployment setting: its `issuer`, the https `jwks_url` its
keys are fetched from, the `audiences` its tokens may carry (`LOOM_JWT_AUDIENCE` when it
names none) and whether it is `enabled`. Its tokens are the end-user tokens above, for that
org alone, and every replica takes a change within `LOOM_ORG_IDENTITY_CACHE_S`. A later
`org.issuers.set` of the same issuer changes only the fields it names; `org.issuers.get`
lists the org's issuers and `org.issuers.delete` removes one.

```bash
loom call org.issuers.set org=acme issuer=https://chat.acme.example \
  jwks_url=https://chat.acme.example/.well-known/jwks.json audiences:='["chat"]'
```

When the issuer also signs tokens for other applications, name the claims each of its
tokens must carry with `required_claims`: a claim name and its exact value, or a prefix
ending in `*`, at most 16. A token that misses one, such as a token the service issued to
another application, is refused 401 with `reason: authorized_party`. A later set that
leaves the field out keeps the conditions, and `required_claims:='{}'` clears them. A
platform issuer takes the same `required_claims` key in its
`LOOM_JWT_END_USER_ISSUERS_JSON` entry.

```bash
loom call org.issuers.set org=acme issuer=https://chat.acme.example required_claims.azp=chat-app
```

Until every replica runs a build that enforces them, a set that names conditions answers
503 `rollout_incomplete`; retry once the upgrade has finished.

An issuer the deployment already accepts (`LOOM_JWT_ISSUER`, `LOOM_JWT_TRUSTED_ISSUERS` or
an entry of `LOOM_JWT_END_USER_ISSUERS_JSON`) is refused, and so is a `jwks_url` that is not
https at a public address; each key fetch is vetted again. With ClickHouse alone the ops
answer 409, and end-user issuers are the deployment's alone. Behind a router, an end user's
token goes to the cell of the org it names, so one issuer serves orgs on every cell
([cells](../architecture/cells.md#the-router)). The rules are in
[security](../architecture/security.md#an-orgs-own-end-user-issuers).

## Revoke and rotate

**One token or one subject.** `loom revoke-token` writes `loom.revoked_tokens` (it needs the
configured ClickHouse, `LOOM_CH_*`). Verification checks a token's `jti` and its `sub`
against the set.

```bash
loom revoke-token --jti <jti>                                    # exactly one token
loom revoke-token --subject lee --org acme --reason "left"       # every token of lee in acme
loom revoke-token --subject lee --org acme --issued-before <ISO-8601>  # only those issued before
loom revoke-token --subject sa:ci-bot --reason "laptop lost"     # every token of a bot's name
loom revoke-token --jti <jti> --expires-at <token exp, ISO-8601> # let the row lapse with the token
loom revoke-token --list                                         # unexpired revocations
```

A subject name is an org's: `--org` names the org the revocation holds in, and the same
name's account in another org keeps working, so revoking a person in every org is one run
per org. A token of no one org (`*`) is refused by its subject's revocation in any org. An
end user's key (`<org>/user:<id>`) names its org, and an `sa:` name is unique in the
deployment, so neither takes `--org` ([revocation](../architecture/security.md#tokens)).
`--org -` and an org the deployment does not know are refused, since a revocation there
would refuse no token. It knows an org its configuration names or that holds a registered
namespace, and with no router under the ClickHouse authority one its org directory holds
in any state, so a deleted org's subjects can be revoked before a switch to the Postgres
authority ([deployment moves](../operations/deployment-moves.md)).
A subject's row from before revocations named their org still holds in every org; to free
another org's account of that name, revoke the subject in the org meant, then narrow the old
row with `loom revoke-token --jti <subject> --issued-before <now>`
([deprovisioning](../operations/sso.md#deprovisioning-without-scim)). `--issued-before`
keeps a token re-minted after a leak working. Without `--expires-at` the row is kept for ten
years. Revoking a service account from the dashboard (`/v1/me/service_accounts.revoke`)
revokes its subject the same way, along with the grants the token held.

A `--subject` revocation with neither `--issued-before` nor `--expires-at` is for good: it
also marks revoked, in their token lists, the service accounts and MCP tokens the subject
made, directly or through its tokens, so their names come free, and it reports how many of
those tokens and of the subject's sign-in sessions it ends. Run again, it writes nothing and
says the subject is already revoked: the first revocation's reason and author stay. A
platform admin every org admits does the same with `POST /v1/admin/revoke_subject`
([Deprovisioning without SCIM](../operations/sso.md#deprovisioning-without-scim)); one that
an org refuses ([whom an org admits](../operations/sso.md#platform-admins)) is answered 403
`AUTH_INSUFFICIENT` for a subject that is not an end user's.
A platform admin reads
the revocations with `GET /v1/admin/revocations`, narrowed to one subject with
`?subject=<subject>`. The route leaves out a row that names an org that refuses the caller
(an org admin removal there, or a revocation of one of its end users) and a row of a bot
registered in such an org, or of one of the bot's agents, whether the row's key or its
revoker names the bot; a revoked service account's row (`sa:<name>-<6 hex>`) names no org
and is listed. `loom revoke-token --list` on the host lists every row.

Every process that verifies tokens keeps its own copy of the set, loaded at start-up and
refreshed every `LOOM_JWT_REVOCATION_CACHE_TTL_SECONDS` (default 30 s), so a revocation
reaches every replica within that window. Until a process has loaded the set once it
refuses tokens with 503 `AUTH_UNAVAILABLE` instead of admitting a revoked one; after that, a
ClickHouse outage keeps the last good copy.

**Every token of a key.** To rotate the signing key:

1. `loom signing-key rotate [--algorithm HS256|RS256]` writes a new key to ClickHouse. It
   starts signing `--activate-in` seconds later (300 by default). It refuses a value under
   twice the slowest `LOOM_JWT_KEYRING_REFRESH_SECONDS` a process recorded in the last two
   hours, a run of `loom knowledge sync` among them (this host's own when none did), so
   every process verifies the key before any token carries it. Old tokens still verify by
   their header `kid`. No restart.
2. Re-mint the tokens you want to keep.
3. `loom signing-key retire <kid>` stops the old key verifying, within one refresh
   interval. `default` can be retired too, for example in an RS256-only deployment; a
   retire that would leave no signing key is refused, and a second retire while one runs
   anywhere in the deployment is refused with "retry in a moment". Retiring a key also
   ends every refresh grant it signed, which cannot be re-minted: each bot that reads as
   people then gets `invalid_grant`, and each person approves again through a new link.

`loom signing-key list` shows the keys. Every replica reads the same table, so a rotation
needs no step on them.

Run the keyring commands with the servers' `LOOM_JWT_SECRET`. The keyring's `default`
row records an HMAC of that root secret, written by the workers leader or the first
keyring command; `rotate`, `retire` and `loom mint-token` refuse to run where
it does not match (a key sealed or a token signed there would not open on the servers),
and the keyring commands refuse when the keyring cannot be read. `/v1/health` reports a
server that never read the keyring (`keyring_not_loaded`), one whose root differs
(`keyring_root_mismatch`), keys it cannot unseal (`signing_keys_unsealable`) and a
keyring that leaves it nothing to sign with (`no_signing_key`; sign-ins answer 503
`NO_SIGNING_KEY`); `loom doctor`'s `signing_keyring` line names the kid that signs. A
workers process answers no `/v1/health`: its log names each failed read of the keyring
and, with metrics exported, its `loom.health.problems{code="keyring_not_loaded"}` series
is 1 until its first read lands.

Replacing `LOOM_JWT_SECRET` itself re-keys everything: tokens signed as `default`, every
keyring key and every stored credential sealed with the old value stop opening. Then run
`loom signing-key record-root` with the new value, so the keyring commands accept it, and
`loom deployment publish --yes`, so the replicas on the new value are ready.

## Letting a bot read as a person

A bot registered with `--delegation consented`
([Bots that read as a person](../operations/sso.md#bots-that-read-as-a-person)) asks each
person for consent before it reads as them. It sends the person a link it gets from
`delegation.consent_link`; the person signs in on the page the link opens, sees the bot, the
namespaces it asks for with a role on each, and the expiry, and approves or denies. What
the page lists is the bot's roles on the namespaces the person reads themself, through
their own grants, each at the lower of the bot's role and the person's: a namespace the
person cannot read is not named, even to an org admin, whose role reaches past their
grants. The consent records each namespace at the role shown: a token carries the lower
of that role and the bot's role at its exchange, never above the person's. The consent
lasts `LOOM_AUTH_DELEGATION_MAX_DAYS` (90 days by default), and the link
`LOOM_AUTH_DELEGATION_LINK_TTL_S` (600 s). The feature is off until
`LOOM_AUTH_DELEGATION_ENABLED` is on.

```bash
# the bot, with its own token
loom call delegation.consent_link platform_user_hint=ada@example.com \
  return_url=https://helpdesk.example.com/loom/callback code_challenge=<S256 challenge>
# the person, from their own sign-in, with the link's state
loom call delegation.grant state=<state>
```

`delegation.grant` answers the person's own first-party session only; another caller gets
403 `AUTH_INSUFFICIENT`. An expired link answers 409 `PRECONDITION_FAILED` with
`reason: link_expired`, one used already `reason: link_spent`, and a bot that reads nothing
the person can read 422 with `reason: nothing_to_approve`. Once the link is spent, a consent
that may not have been recorded answers 503 with `reason: not_recorded`, and
`outcome_unknown: true` once the consent's write was sent; one recorded whose code could not
be signed answers 503 with `reason: bot_not_told`. Neither is retryable, so the person asks
the bot for a new link. The person must be the one the link was made for: their verified
email, an alias of theirs or their login name. A person whose sign-in Loom has revoked,
outright or by a cutoff after the sign-in, gets 403 with `reason: revoked`, and nothing is
recorded. A link's state is at most 2048 characters, which a sign-in at an identity provider
can carry, and the `platform_user_hint`, the return URL, the `client_state` and the
audiences share it: `delegation.consent_link` answers 422 with `reason: link_too_long` when
they make it longer, with `field: audiences` when the link fits without the audiences.

### A consent bound to audiences

A bot whose answers for the person reach others too (a team channel, a public thread) asks
for those audiences in the link: `audiences`, at most 8, each `group:<id>` of the org,
`everyone` or `public`. A person (`user:...`) answers 422 `consent_audience_kind`, and a
group the org does not have or that has no member yet, or another spelling,
`audience_unresolved`, as a read under such a group is. The page tells the person who may
see what the bot reads for them, a group by its display name, and the approval binds every
token of the consent to one of the audiences (the `aud_principal` claim): each content read
with it is answered for that audience, and a request naming another is refused 403
`audience_bound`. A consent of several audiences needs the bot to name one in the
`aud_principal` form field of the redemption or exchange, which the answer echoes:

```bash
loom call delegation.consent_link platform_user_hint=ada@example.com \
  return_url=https://helpdesk.example.com/loom/callback code_challenge=<S256 challenge> \
  'audiences:=["group:support", "everyone"]'
# later, for a reply in the support channel
curl -s https://loom.example.com/oauth/token ... -d aud_principal=group:support
```

Without the field, a consent of several answers `invalid_request` with `reason:
audience_ambiguous`; an audience the consent does not name, or any audience for a consent
that names none, answers `invalid_target` with `reason: audience_not_permitted`, and a code
sent with it stays unspent. A consent that names no audience binds none: its tokens read as
the person, and each request may name an audience of its own. Until every replica binds
such tokens, a link that asks for audiences answers 503 `rollout_incomplete` and an
exchange that would bind one 503 `temporarily_unavailable` with `Retry-After: 30`.

### Tokens that read as the person

The approval sends the person's browser to the bot's return URL with a `code` that lasts
60 seconds. The bot redeems it once at `/oauth/token`, proving its key as it does for its
own tokens, with the verifier of the challenge it sent and the same return URL:

```bash
curl -s https://loom.example.com/oauth/token \
  -d grant_type=authorization_code -d code=<code> -d client_id=helpdesk \
  -d redirect_uri=https://helpdesk.example.com/loom/callback -d code_verifier=<verifier> \
  -d client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer \
  -d client_assertion=<a fresh assertion signed with the bot's key>
```

The answer holds an `access_token` and a `refresh_token`, the bot's refresh grant for this
person, which it keeps. For each later token it exchanges the grant with a fresh assertion
(RFC 8693 token exchange):

```bash
curl -s https://loom.example.com/oauth/token \
  -d grant_type=urn:ietf:params:oauth:grant-type:token-exchange -d client_id=helpdesk \
  -d subject_token=<refresh grant> \
  -d subject_token_type=urn:ietf:params:oauth:token-type:refresh_token \
  -d actor_token=<a fresh assertion signed with the bot's key> \
  -d actor_token_type=urn:ietf:params:oauth:token-type:jwt
```

An access token lasts `LOOM_AUTH_DELEGATION_TOKEN_TTL_S` (300 s by default, at most 900),
never past the consent. Its subject is the person, with the bot in `act` and the consent in
`delegation_id` (`/v1/whoami` shows both). It reaches the namespaces the person approved,
at the lower of the role approved there and the bot's role then (viewer for a read-only
bot), and only where the person still holds a grant, except an org-readable code repository inside the bot's roles, which it reads with
no grant as anyone in the org does. The bot's working namespace, one whose `working_for`
names the bot, is the other exception: the token reaches it at the bot's role up to writer
without the person's approval or grant, and serves its rows only when the person and the
audience read each namespace of its default label
([a bot's runs for people](../architecture/labels.md#a-bots-runs-for-people)). It reads
mirrored documents as the person. Its writes record `process:<person>` as their actor: the
person's, made by an agent, so the bot is judged as an agent wherever Loom tells a person
from one (document protection, hidden text, Agent drafts, draft and proposal decisions,
verifying as a person). The request ledger records the person as `subject` and the bot as
`impersonated_by`, and the bot's rate limit counts its calls for every person together.

The token is served by the op endpoint over HTTP and MCP, downloads, uploads, the
assistant's chat route, the task-watch stream and `/v1/whoami`. Every other route,
`/v1/me/*` and the admin routes among them, answers it 403 `AUTH_INSUFFICIENT` with
`reason: delegation_route`: those routes act for the person with no namespace to bound
them, so the person's tokens, sharing and default namespace stay theirs alone.

`assistant.ask` takes only a token that outlives an answer (`LOOM_ASSISTANT_ANSWER_TTL_S`,
600 s by default), so it refuses a delegation token of the default lifetime with 403
`reason: token_expires_soon`: an answer's token never outlives the token it was made from,
and an answer cut off at that expiry would end half-read. A deployment whose bots ask the
assistant sets `LOOM_AUTH_DELEGATION_TOKEN_TTL_S` above `LOOM_ASSISTANT_ANSWER_TTL_S` (for
example 900 and 600), and the bot asks with a token it has just exchanged.

Both answers carry `consent_expires_at`, when the consent ends, and the access token
carries it too (`/v1/whoami` answers it).

An exchange whose consent was revoked or has expired, or whose refresh grant passed its own
expiry, answers 400 with `reason` beside the OAuth error:

```json
{
  "error": "invalid_grant",
  "reason": "delegation_required",
  "consent_link": "https://loom.example.com/oauth/delegate?state=...",
  "error_description": "the person's consent for this bot is not live: show them consent_link, to them alone"
}
```

`consent_link` is a fresh consent link for the same person, asking for the audiences the
lapsed consent bound. The server cannot make up the PKCE challenge or the return URL a link
needs, so it signs one only when the exchange sends them: `consent_code_challenge` (the
S256 challenge of a verifier the bot keeps for the person), `consent_return_url` (one of
the bot's registered redirect URIs) and optionally `consent_client_state`. Without them the
refusal carries `reason` alone, and the bot asks `delegation.consent_link` itself, as it
does when those audiences would make the link longer than a sign-in carries. A malformed
challenge, an unregistered return URL or a state over 512 characters answers
`invalid_request` naming the field. The SDK helper below always sends them.

The exchange also answers `invalid_grant`, with no `reason`, for a code that is spent,
expired, another bot's or sent with another verifier or return URL, and for a refresh grant
that is another bot's or that this deployment did not sign; `unauthorized_client` for a bot
no longer registered with `--delegation consented` and while `LOOM_AUTH_DELEGATION_ENABLED`
is off; 429 `temporarily_unavailable` once the bot's exchanges for all its people pass
`LOOM_WORKLOAD_EXCHANGES_PER_TRUST` in 10 minutes; and 503 `temporarily_unavailable` with
`Retry-After: 30` during a rolling upgrade that has not reached every replica. A redemption
answered 503 for a read that failed leaves the code unspent, so the bot sends it again.

Each request with the token is checked again, and answers 401 `AUTH_INVALID` with one of
three reasons once the token no longer stands:

- `revoked`: the consent was revoked, the bot was disabled or replaced, or the person was
  deactivated over SCIM, and the revocation list holds it;
- `invalid`, with a message that the person is not actively provisioned: the identity
  provider deactivated the person over SCIM;
- `delegation_inactive`: delegation is turned off, or the bot or the person's account is
  no longer active and the revocation list does not hold it yet.

On any of the three the bot exchanges again, and asks the person to approve again when the
exchange answers `delegation_required`. A request answers 503 `AUTH_UNAVAILABLE` when the
revocation list, the bot or the person's account cannot be read. How it is checked:
[bots that read as a person](../architecture/delegation.md).

### Renewing a consent

From `LOOM_AUTH_DELEGATION_RENEW_NOTICE_DAYS` (7 by default, at most half of
`LOOM_AUTH_DELEGATION_MAX_DAYS`; 0 sends none) before a consent ends, every exchange answer
and the delegation token's `/v1/whoami` carry `renewal_link`. The bot shows it to the person
alone; it lives as long as any consent link (`LOOM_AUTH_DELEGATION_LINK_TTL_S`), so the bot
shows the newest one it was answered, at most once a day. The person signs in on the same
page, which names the consent's bot, its namespaces they can still read with the role on
each, and the new end, and Approve extends the same consent by
`LOOM_AUTH_DELEGATION_MAX_DAYS` from that moment. The browser goes back to the return URL
the exchange sent with `state` and `renewed=1` and no code, or the page says "Renewed until"
when there is none. No request is refused in between: the bot's refresh grant outlives the
consent, the next exchange mints tokens past the old end, and its answer carries a
re-signed `refresh_token` for the later end, which the bot keeps in place of the old one.
Deny changes nothing, and either answer spends the link. A renewal link opened by another
person, a stale one, or one for a consent that has ended records nothing.

### Bots that read as you

A person lists the consents they gave and revokes any of them; an org admin lists every
person's. In the dashboard, a person uses **Settings → Connected accounts → Bots that read
as you**. From the CLI:

```bash
loom call delegation.list scope=own
loom call delegation.revoke consent_id=<id>
# an org admin: every person's, or one bot's or one person's
loom call delegation.list scope=org bot=helpdesk
loom call delegation.list scope=org person=ada@example.com
```

Each row names the consent's `consent_id`, the bot, the person, the namespaces, the
`audiences` (each token of the consent is bound to one of them; empty binds none, so its
tokens read as the person and each request may name an audience), `audience_names` (each of
them in words, a group by its display name), `granted_at`, `expires_at`, `last_used_at`
(when a token was last issued under it, or null for none in 30 days) and `renewable` (it
ends within the renewal notice; the bot asks the person again first). A page holds `limit`
rows (50 by default, at most 200); pass the answer's `next_cursor` as `cursor` for the
next. The namespaces are cut to the caller's own view of the org: one the person can no
longer read, or a restricted namespace an org admin holds no grant on, is not named, a row
cut this way answers `last_used_at` null, and a consent the caller's view reaches none of
is not listed. When the last uses cannot be read within 150 ms, which an org with millions
of exchanges in 30 days can take, `last_use_unread` is true and every row answers null.
When the group names cannot be read, each group is named `a group whose name could not be
read`, and the rows are still listed.

Both ops answer only a sign-in session of the person, an MCP client's included, or an org
admin; a token a bot holds to read as the person gets 403 `AUTH_INSUFFICIENT`.
`delegation.revoke` is admitted for the consent's person, an org admin whose view reaches
one of its namespaces, and an admin of a namespace it names; for anyone else it answers 404
`RESOURCE_NOT_FOUND`, the same body as for an unknown id. Its answer's `revoked` is false
when the consent was revoked already, and `effective_within_s` is the revocation list's
refresh (`LOOM_JWT_REVOCATION_CACHE_TTL_SECONDS`, 30 s by default): the bot's next request
under the consent is refused within it on every replica, and its next exchange answers
`delegation_required`.

### Group consent by an org admin

An org admin can consent once for every member of a group, so a bot reads as any of them
with no approval page: in the dashboard, **Users → Bots**, the bot's **Details** →
**Group consent**, or from the CLI:

```bash
# GNU date: 30 days from today, within the range the paragraph below gives.
loom call delegation.admin_consent.set bot=helpdesk group=support-team \
  expires_at="$(date -u -d '+30 days' +%Y-%m-%dT00:00:00Z)"
loom call delegation.admin_consent.list bot=helpdesk
loom call delegation.admin_consent.revoke bot=helpdesk group=support-team
```

`group` is the group's id as group grants name it, without `group:`. The consent records
the bot's roles when it is set, each namespace at the bot's role there, and ends at
`expires_at`, which must be after now and at most `LOOM_AUTH_DELEGATION_MAX_DAYS` ahead; a
second `set` for the same bot and group takes the new expiry and roles and keeps the admin
who created it (`created: false`). The
three ops answer an org admin of the org on a token they use themselves: a token another
minted for them, a bot reading as them, an impersonated token or a service account gets
403 `AUTH_INSUFFICIENT` with `reason: person_required`, and anyone who is no org admin of
the org gets 403. `set` answers 422 with `reason` `not_delegation_bot` for a bot
not registered with `--delegation consented`, `no_ceiling` for one that reads no namespace,
`expires_at` for an end out of range, `group_unknown` for an id no group with members holds,
and `too_many_group_consents` when the org holds 1000 live group consents; 403
`delegation_disabled` while `LOOM_AUTH_DELEGATION_ENABLED` is off; and 503
`rollout_incomplete` until every replica runs the release that stores group consents. `revoke` works with the
setting off and for a disabled bot, so an admin can always end one, and answers `revoked:
false` when none was live. The listing pages by `limit` (100 by default, at most 500) and
`next_cursor`, cuts each consent's namespaces to the admin's own view, and leaves out one
the view reaches none of.

A group consent's token reads as the member with the bot's role on each namespace. On a
[restricted namespace](#restricted-namespaces-classificationrestricted) that role counts
as `writer` at most, as for every delegated token, so a bot registered at `admin` there
never administers it, though the member holds an admin grant: it does not approve
requests or grant roles there. The same holds for a person's own consent recorded at
`admin` while the namespace was standard, once the namespace is restricted.

The bot asks for a token with a person assertion in place of a refresh grant: a JWT signed
by one of its registered keys, with header `typ: loom-person+jwt` and claims `iss` the bot's
name, `sub` the person's email address, `aud` the token endpoint, `iat`, `exp` at most five
minutes after it, and `jti`. Each assertion is taken once.

```bash
curl -s https://loom.example.com/oauth/token \
  -d grant_type=urn:ietf:params:oauth:grant-type:token-exchange -d client_id=helpdesk \
  -d subject_token=<person assertion> \
  -d subject_token_type=urn:ietf:params:oauth:token-type:jwt \
  -d actor_token=<a fresh assertion signed with the bot's key> \
  -d actor_token_type=urn:ietf:params:oauth:token-type:jwt
```

The person is found by that address in the bot's org, and the group consents that cover
them are those whose group holds them, as their group grants read it. The token reads as
the person, as a personal consent's does, and also names the group: every request checks
that the person is still in it, and a person removed from the group gets 401
`delegation_inactive` within the group cache's poll (`LOOM_ACL_WATERMARK_POLL_SECONDS`, 1 s
by default). An address that names no person, a person no live group consent of the bot
covers, and a member who opted out all get the same answer, 400 `invalid_grant` with
`reason: delegation_required` and, when the exchange sent the consent fields, a
`consent_link` for that address: the bot cannot tell them apart. A personal consent of the
same person and bot is served through its refresh grant first, so it outranks the group. An
org admin's group consent names no audience, so the exchange refuses any `aud_principal`
with 400 `invalid_target` and `reason: audience_not_permitted`, before it spends the
assertion or reads the person, and answers every person alike. A person whose own live
consent to the bot names audiences gets the `delegation_required` answer, with a link that
asks for those audiences: a group consent's token would read wider than they consented to.
Their approval of such a consent ends the group-consent tokens the bot holds for them
within the revocation refresh (`LOOM_JWT_REVOCATION_CACHE_TTL_SECONDS`, 30 s by default):
the revocation is written before the approval spends the link and holds 1265 s, about 21
minutes: the longest token lifetime, the JWT leeway's cap, the time the consent's write may
take to land and the replicas' clock skew. Should their own consent end within that time or
be approved again without audiences, or the approval not land (a spend answered 503 and not
sent again, a link already spent, a consent write that failed after the spend), the exchange
answers them `delegation_required` until the revocation lapses.
No renewal link is answered for a group consent: its org admin renews it. Until every
replica runs the release that checks the group on each request, the exchange answers 503
`temporarily_unavailable` with `Retry-After: 30` before either assertion is spent.

### Opting out of a group consent

A member's own listing (`delegation.list` with `scope=own`, Connected accounts → Bots that
read as you) shows each group consent that holds them with `kind: admin_group`, its `group`,
and `opted_out`. Their `delegation.revoke` of that consent's id opts them out of the bot
reading as them through any group (`opted_out: true`, `revoked: false`): the consent stands
for everyone else, the person's group-consent tokens are refused within
`effective_within_s`, and the bot's next exchange for them answers `delegation_required`.
Opting out again writes nothing. There is no op to take an opt-out back: a person who wants
the bot again approves it on the page its consent link opens, which records a personal
consent the opt-out does not touch. An org admin who names a group consent that does not
hold them gets 422 `reason: use_admin_consent_revoke`; anyone else gets the 404 of an
unknown id.

## Where to use it

- `delegation.admin_consent.list`
  ([reference](../reference/operations/delegation.md#delegationadmin_consentlist)): in the
  dashboard, Users → Bots → Group consent for an org admin;
  `loom call delegation.admin_consent.list`; over MCP through `loom_op`.
- `delegation.admin_consent.revoke`
  ([reference](../reference/operations/delegation.md#delegationadmin_consentrevoke)): in the
  dashboard, Users → Bots → Group consent for an org admin;
  `loom call delegation.admin_consent.revoke bot=<bot> group=<group>`; not served over MCP,
  because only an org admin decides.
- `delegation.admin_consent.set`
  ([reference](../reference/operations/delegation.md#delegationadmin_consentset)): in the
  dashboard, Users → Bots → Group consent for an org admin;
  `loom call delegation.admin_consent.set bot=<bot> group=<group> expires_at=<time>`; not
  served over MCP, because only an org admin decides.
- `delegation.consent_link`
  ([reference](../reference/operations/delegation.md#delegationconsent_link)): a bot calls it
  with its own token, with `loom call delegation.consent_link`, or over MCP through
  `loom_op`; no dashboard page calls it.
- `delegation.grant` ([reference](../reference/operations/delegation.md#delegationgrant)): the
  person approves on the authorization page the consent link opens, or with
  `loom call delegation.grant` from their own sign-in; not served over MCP, because only
  the person approves.
- `delegation.list` ([reference](../reference/operations/delegation.md#delegationlist)): in the
  dashboard, Connected accounts → Bots that read as you for a person;
  `loom call delegation.list` with `scope=own`, or `scope=org` for an org admin; over MCP
  through `loom_op`.
- `delegation.revoke` ([reference](../reference/operations/delegation.md#delegationrevoke)):
  in the dashboard, Revoke, or Opt out on a group row, on Connected accounts → Bots that read
  as you; `loom call delegation.revoke` with `consent_id=<id>`; over MCP through `loom_op`.
- `grants.resolve` ([reference](../reference/operations/grants.md#grantsresolve)): a
  program that keeps a namespace's grants in step with an external directory calls it with
  an admin's token, or `loom call grants.resolve 'subjects:=["alice@example.com"]'`, or
  `agent.grants.resolve` in the Python SDK; over MCP through `loom_op`; no dashboard page
  calls it.

## Related

- [Identities and namespaces](../concepts/identities-and-namespaces.md)
- [Namespaces and sharing](../features/namespaces-and-sharing.md)
- [Security architecture](../architecture/security.md)
- [Audit](../features/observability/audit.md)
