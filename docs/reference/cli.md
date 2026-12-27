# CLI reference

`loom` is the one command-line entry point for running, maintaining and
connecting to a Loom deployment. It is the `loom` console script of the server
package (`pyproject.toml`, `[project.scripts]` → `server.cli:main`). The server
package's parser tree lives in `server/cli/app.py`, with one module per command
family under `server/cli/`; the tree of the Python SDK's commands is
`loom.cli.build_parser` in `sdk/python/loom/cli.py`, with one module per family
beside it. The table at the end of this page is generated from both.

## Where it runs

| Where                                              | How                                                                | Use it for                                                                                             |
| -------------------------------------------------- | ------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------ |
| Inside the server image                            | `docker exec loom-server loom <command>` (the web container)       | Operator commands against the deployment's own settings: `doctor`, `migrate`, `mint-token`, `reembed`. |
| Inside the workers container of a split deployment | `docker exec loom-workers loom <command>`                          | Long-running maintenance you want off the web tier: `code backfill`, `code stats`.                     |
| A checkout                                         | `pip install -e .` from the repository root, then `loom <command>` | `up`, `install`, `demo`, and development against a local stack.                                        |

Inside a container the settings are the container's environment. From a
checkout, `loom` first loads the `.env` in the working directory (or the file
`LOOM_ENV_FILE` names; empty for none) into the environment the way compose's
`env_file` does, without overriding variables your shell already exports. That
matters for provider keys: an embedding command run from a checkout without the
key its embedder needs stops with an error that names the key, and writes nothing.
A file it cannot read or decode, or with a value the environment refuses (a NUL
byte), stops the command with exit code 2 and `✗ cannot load <file>: <error>`. `loom lite`
and the Python SDK's commands skip that load: an SDK command reads its session, and Lite
reads `loom.env` in its data directory (or the file `LOOM_ENV_FILE` names), which stops
it the same way when it cannot be read or decoded.

Commands fall into three kinds:

- **Operator commands** read `server/settings/` and talk to ClickHouse directly
  (`migrate`, `reembed`, `code backfill`, `revoke-token`, the backfills and
  repairs). They run with the deployment's credentials, so run them where those
  credentials live.
- **Client commands** talk to a running server over HTTP with a URL and a token.
  `LOOM_CONFIG_FILE` moves `~/.loom/config.json` for all of them, and a line that names
  the config file as the source of a token or an address names the file read. `init`,
  `demo`, `ingest-transcript`, `import-native-memory`, `workers status`, the
  `knowledge source`, `knowledge vector-search`, `knowledge schema-checks` and
  `knowledge query-history` commands and `doctor --client` send each request to the
  address they resolved and follow no redirect: an address that answers one, such as a
  proxy that redirects `http` to `https`, ends the call with that status and a line that
  says the address answers a redirect, and the address to give is the one it redirects
  to. `loom doctor --client` reports such an address as a failed `client:server` check.
  `reextract` follows none either: a call answered with any status outside 2xx is a
  failed call, which the report counts and names by that status. The line of a redirect
  holds nothing of its body and says to give `--base-url` the address it redirects to.
  The address a command takes is an `http` or `https` address with a host that holds no
  `@`, and no `%40` in its host part, where it would read as an `@`. The command sends
  nothing to any other value: `ingest-transcript`, `workers status` and the
  `knowledge source`, `knowledge vector-search`, `knowledge schema-checks` and
  `knowledge query-history` commands say so in a line.
  For a value that is no `http` or `https` address with a host, the line shows it as
  given when it holds no `@`, `?` or `#` and no `%40` in its host part, with a character
  that is not printable escaped and, for all but `ingest-transcript`, the path of the
  request after it, and `<server-url>` otherwise; `init` and `demo` say so for a value
  the line shows as given. For an `http` or `https` address with a host that holds an
  `@`, the line shows the address without its `user:password@`, query or fragment,
  followed for all but `ingest-transcript` by the path of the request when the address
  holds no query or fragment, and says
  `give the server's address alone, without user:password@`; where what stands before
  the `@` cannot be told from a path, and for a `%40` in the host part, it shows
  `<server-url>` and adds `an @ in its path is written %40`. The commands send no
  credential to a proxy in front of the server, so such a proxy has to let the Loom
  token through; a forward proxy is named by the `HTTPS_PROXY`, `HTTP_PROXY` and
  `NO_PROXY` variables, which the commands read. `memory-search`, `export`,
  `import` and `reextract`, and `import-recall` and `import-brain` with
  `--base-url`, print the line of an address they do not take alone on standard error
  and exit 1 before they send anything; a `--dry-run` of `reextract`, `import-recall` or
  `import-brain`, which sends nothing, does not, and neither does an `import-recall`
  that finds nothing to import. A token from `--token`,
  `LOOM_API_KEY`, a token file or the config file is sent without the white space at its
  ends. One that holds a character outside printable ASCII, such as a line break inside it,
  ends the command (exit 1) before a request is built or an entry is written, with a line
  that names where the token came from and holds no part of it. `loom doctor --client`
  reports it as a failed `client:token` check: none of the doctor's own requests carries
  such a token, and it does not start the code hook's check script while the token a run
  without `--token` finds is one.
  - `install`, `init` and `demo` take `--server-url` (`--base-url` on `demo`) and, except
    `init`, `--token`, resolved in the plugin hooks' order: the URL from `LOOM_BASE_URL`, then
    `~/.loom/config.json` `url`, else `http://localhost:7777`; the token from `LOOM_API_KEY`,
    then the file `LOOM_API_KEY_FILE` names, then `~/.loom/config.json` `token`, then, with
    that variable unset, `~/.loom/token`. A `loom install` line that `loom install`,
    `loom up` or `loom doctor --client` prints for you to run names the `--server-url` when a
    run given none would resolve another server, the `--name` when the entry is not `loom`,
    and the `--toolset` a `loom install` run was given. It ends in `--token '<token>'` unless
    a run given no `--token` resolves the token the printing run used, which is never
    printed. It always ends so where a fix of the doctor replaces a token the server refused,
    and in the line of `loom up` for a stack in single-user mode, which has no token. An
    address that holds a `user:password@` part, a query or a fragment is printed as
    `--server-url '<server-url>'`. `loom install` refuses each of the two placeholders
    (exit 2) before it writes anything: write the token and the address in their place.
    `loom init`, which takes no `--token`, refuses the address placeholder, and the token
    placeholder as its `--token-path`, which is how its parser reads `--token` (exit 2),
    before it signs anything up. Both commands also judge the address they read from
    `LOOM_BASE_URL` or the config file's `url`, and name it as `--server-url`. A value is
    judged as the command uses it: without the white space around it and, for the address,
    without its trailing slashes.
  - `memory-search`, `ingest-transcript`, `import-native-memory`, `export`, `import`,
    `workers status` and the `knowledge source`, `knowledge vector-search`,
    `knowledge schema-checks` and `knowledge query-history` commands take `--server-url` (also
    spelled `--server`), `--token` and `--profile`, and put the session `loom login` stored into
    both orders. The URL: the
    flag, then `LOOM_BASE_URL`, then the server the profile `LOOM_PROFILE` (else `default`)
    signed in to, then `~/.loom/config.json` `url`, else `http://localhost:7777`. The token: the
    flag, then `LOOM_API_KEY`, then the file `LOOM_API_KEY_FILE` names, then that profile's
    session when it signed in to the resolved server, then `~/.loom/config.json` `token`,
    then, with `LOOM_API_KEY_FILE` unset, `~/.loom/token`. `--profile NAME` signs the call with
    that profile's session on the server it signed in to, ahead of the environment and of
    saved tokens; the command refuses (exit 2) a profile that is not signed in, `--profile`
    with `--token`, and `--profile` with a `--server-url` that names another server. Given
    `--server-url '<server-url>'` or `--token '<token>'`, the placeholders a printed command
    holds, the command refuses (exit 2) before it reads a session or sends a request; a run
    that resolves no server, the `--dry-run` or `--list` of `ingest-transcript --file`, is
    not refused. A session's token is sent only to the server it signed in to, and is
    refreshed once when that server answers 401. It is sent without the white space at its
    ends. When the token a command reads as it starts holds a character outside printable
    ASCII, the command ends (exit 1) before a request is built, with the reason the SDK's
    commands print, which names `login:<profile>` and holds no part of the token. When that
    token is only white space it is no token: the command goes on as one that found none (it
    sends no `Authorization` header, or refuses with `not signed in` and a `loom login` line,
    exit 2), and no saved
    token stands in for it. A token a refresh answers that holds a character outside printable
    ASCII is not sent: its reason is printed and the 401 stands. A stored session that cannot
    give a token ends the command (exit 1): no saved token stands in for it. The session is
    read through the Python SDK (`pip install clickhouse-loom`), which must be of the same
    release as the server package (from a clone, `pip install ./sdk/python`); without the SDK these
    commands resolve in the hooks' order and refuse `--profile`. `memory-search` and the
    `knowledge source`, `knowledge vector-search`, `knowledge schema-checks` and
    `knowledge query-history` commands print after their text, on standard error,
    `not applied by the server: <field>, ...` for a field the server served the call without
    and one `degraded: <entry>` line for each part the answer is missing; with `--json` the
    answer printed holds both, and `knowledge source search --json`, which prints the `live`
    section alone, prints the lines too. A field that `knowledge source add` or
    `knowledge source update` sent and the server served the call without is no such note:
    after the answer the command prints
    `not applied by this server: <field>, ...; try again after the upgrade` (after an add,
    which made the source, `...; the server stored the source without it`, then, for
    recording links, retention and exclusion rules, how to set them after the upgrade) and
    exits 1. `ingest-transcript`, `import-native-memory`,
    `export`, `import` and `reextract`, and `import-recall` and `import-brain` with
    `--base-url`, send many calls and print counts, so each prints, on standard error
    after its own output, one line for each distinct note its answers carried and the
    number of calls that carried it,
    `not applied by the server: <field>, ... (in <n> calls)` or
    `degraded: <entry> (in <n> calls)`, the highest number of calls first and then by text,
    at most 20 lines and then `and <n> more distinct notes not shown`;
    `dry run: nothing was written; re-run with --apply to write`, where a dry run ends with
    it, follows them. A command one of these prints for you to run next carries the
    `--server-url`, `--profile` and `--org` you gave; a `loom call` or `loom proposals` line
    carries them as `--server`, `--profile` and, where the call names no org in a field,
    `--org`, and a `loom login` line `--server` and `--profile` only. For a run given
    neither `--server-url` nor `--profile`, a `loom call` or `loom proposals` line is left
    without a server only when the run read neither `LOOM_BASE_URL` nor `LOOM_PROFILE` and
    reached the server the `default` profile signed in to or, with no session stored,
    `http://localhost:7777`; a `loom login` line, only when the run read no `LOOM_BASE_URL`
    and reached `http://localhost:7777`, since `loom login` reads no stored session. The
    line of any other such run names, as `--server`, the server the run reached: `loom login`
    reads no `~/.loom/config.json`, none of these commands reads a `.env` file, and the
    shell the line is run in need not hold a variable the run was given. A run given no `--profile` that
    signed its call with the session of the profile it read from `LOOM_PROFILE` names that
    profile, as `--profile`, on a `loom call` or `loom proposals` line: in place of the
    server when it was given no `--server-url`, and beside the address when it was given
    one. A `loom login` line of a run given no `--profile` names the profile the run read
    from `LOOM_PROFILE` beside the server. Such a
    command never carries `--token`: it resolves its token as any run does. One printed
    by a run given `--token` and no `--org` names, as `--org`, the org that token signs
    for. Every line
    that names the server shows the address without any `user:password@`, query or
    fragment, and as `<server-url>` when it cannot be shown without one. An undo line
    names the server the import wrote to.

  For an agent (`LOOM_CLIENT_ID` with a workload token) they use only `--token` or
  `LOOM_API_KEY`, never a saved token or a `loom login` session, and refuse (exit 2) without
  one; `loom install` refuses whatever `--token` says, `loom init` refuses before it signs
  anything up, and `loom call` exchanges the workload token itself.

- **SDK commands** are the Python SDK's own (`loom.cli`; `python -m loom …` runs them
  with only the SDK installed), so the server package's `loom` needs
  `pip install clickhouse-loom` for them. `loom` hands their arguments to the SDK before
  it loads a checkout's `.env`, so the checkout's `LOOM_BASE_URL` and `LOOM_API_KEY` do
  not replace your own session. They follow `loom compliance` at the top of the
  [table](#commands), from `loom login`, as the help of `loom` lists them.
  - `loom login [--server URL] [--profile NAME] [--no-browser] [--org ORG [--wait S]]`
    signs in with a one-time code, with `--org` at that org's
    [cell](../architecture/cells.md), as the router's lookup names it. `--server` takes
    the server's address alone, and `loom login` refuses one that holds a
    `user:password@`, a query or a fragment before it sends anything.
  - A command takes `--profile`, and one that calls a server also takes `--server`, whose
    default is `LOOM_BASE_URL`, then the server `loom login` signed in to, then
    `~/.loom/config.json` `url`, then `http://localhost:7777`; with `--profile` it is the
    server that profile signed in to. Its token, first found: `LOOM_API_KEY`, a bot's
    `LOOM_CLIENT_ID`, the file `LOOM_API_KEY_FILE` names, the stored session when it signed
    in to that server, `~/.loom/config.json` `token`, then, with `LOOM_API_KEY_FILE` unset,
    `~/.loom/token`: the server package's order, with the bot where an agent there takes
    no saved token. `loom login` reads no stored session, so its `--server` defaults to
    `LOOM_BASE_URL`, then `http://localhost:7777`. `loom logout` acts on the stored
    session, and `loom whoami` asks `/v1/whoami` with the credential `loom call` would
    send, at its server, sends `--on-behalf-of` and `--audience` as the
    `X-Loom-On-Behalf-Of` and `X-Loom-Audience` headers, and prints the server's answer
    as it is, after the credential and the server it asked, so its `act`,
    `acting_for_mode` and `audience` are the endpoint's own. Refused, or answered that
    the server verifies no one with it (exit 1), it names the `loom login` to run for a
    session; a key or bot is to be replaced or unset, the named file replaced, deleted or
    unset, and `~/.loom/config.json` or `~/.loom/token` replaced, deleted or outranked by
    a `loom login`. A refusal of `--on-behalf-of` or `--audience` names no credential: a
    value no header can carry is refused before anything is sent (exit 2), and the
    server's refusal of either header, such as a subject no trusted caller may act for,
    prints as that error (exit 1). A call that sent no token and is refused for it names, in place
    of the server's line, `LOOM_API_KEY`, the `loom login` to run and `~/.loom/token`, or
    the file `LOOM_API_KEY_FILE` names. That file is read as the server package reads it:
    the path as written and the whole file. While the default profile holds a session for
    another server, it names no `loom login` of that profile, which would end the
    session: it names the `loom whoami --profile` that asks it and the `loom login` that
    signs in beside it under another profile, and no other of these commands names a
    `loom login` of that profile either. `loom login` refuses that profile's placeholder
    `<name>`. `loom logout` takes `--profile` alone; `loom instructions sync` and
    `loom git-hook` work on local files and take neither.
  - `loom token create|list|revoke` makes, lists and revokes your own tokens for CI and
    agents, and `loom call` reaches any operation or route with the session
    ([Calling an operation](#calling-an-operation)).
  - A command prints text. `--json`, on the commands whose row lists it, prints JSON in
    place of the text: the operation's answer, or what that command's `--help` says it
    prints instead. `loom call`, `loom whoami` and `loom token` print JSON without the
    flag.
  - A command that words an operation's answer prints after its text, on standard error,
    `not applied by the server: <field>, ...` for a field the server served the call
    without and one `degraded: <entry>` line for each part the answer is missing; where
    `--json` prints the operation's answer, that answer holds both. `loom call` prints
    the first line after its JSON.
  - Where a command's row ends with the fields of an operation, the command takes that
    operation's other fields as tokens ([Operation fields](#operation-fields)).

  See [use Loom without the dashboard](../guides/without-the-dashboard.md).

`loom mint-token` signs locally with `LOOM_JWT_SECRET` after verifying its paired
stores and enrolling as a participant. It refuses when those stores cannot be verified
or enrollment fails, including offline and before the deployment is migrated. Run it
against the deployment's migrated stores.

## Conventions

**Dry run by default for rewrites.** A command that rewrites stored rows
reports what it would write unless it is given `--apply`; `--dry-run` is
accepted and names the default. The two flags are mutually exclusive
(`server/cli/_apply.py`, `add_apply_flags`). A successful dry run ends with
`dry run: nothing was written; re-run with --apply to write` on stderr, so a
command's `--json` output stays alone on stdout. Some commands spell the
same idea with their own flags (`loom reembed --dry-run` counts rows without
writing); the table below lists each command's flags.

**Every write names its principal.** A command's writes are stamped with the
actor `process:cli:<command>` (`server/memory/domain/provenance.py`, `cli_actor`), so
provenance and the audit log say which command wrote a row.

**Every query is attributed.** A command's ClickHouse queries carry the
`log_comment` tag `cli.<command>[.<subcommand>]`, and its reads run in the
`background` traffic class unless the command takes a `--traffic-class` of its
own. `loom serve` is the exception: it is the server, and its requests and
worker passes tag themselves.

**`--json`** on the server package's commands that offer it prints one machine-readable
result on stdout and keeps the human report on stderr. An SDK command's `--json` prints
JSON in place of its text, as the [SDK commands](#where-it-runs) item says.

**A printed command names its run's session.** A command line `loom` prints for you to
run next (the apply after a dry run, the command that reads a row, a sign-in hint) is one
line a shell splits into that command's words, and it carries the `--org`, `--server` and
`--profile` the printing run was given, so it acts on the server and org that run acted
on. What the run read from the environment or from the stored session is not printed: the
next command in the same shell reads the same. The address is printed without any
`user:password@`, query or fragment, and as `<server-url>` where it cannot be shown
without one: write the server's address in its place before you run the command. Three
kinds of line carry less. A `loom login` line carries `--server` and `--profile` only,
since `--org` there picks a cell, and for a run given no `--server` it names the server of
the stored session that run used
([the cases](../guides/tokens-and-grants.md#sign-in-from-a-terminal-or-a-notebook)). A
`loom call --list`, `loom call <op> --help` or `loom call /path` line carries no `--org`,
since it sends none. `loom git-hook` and `loom instructions sync` take no session option.
A command named in a sentence, or as the subject of an error line
(`loom skill delete: ...`), is not a line to copy and carries no option. The server
package's client commands follow the same rule with their own spellings, as the
[client commands](#where-it-runs) item says.

## Common commands

### Run and check a deployment

```bash
loom up                          # from a checkout: create .env, boot Loom, its extractor and ClickHouse, print how to connect
docker exec loom-server loom doctor          # pre-boot checks + the /v1/health problem list, each with its fix
docker exec loom-server loom doctor --json   # the same, machine-readable
loom doctor --client             # also examine this machine as a coding-agent client
docker exec loom-server loom migrate --status              # applied and pending migrations
docker exec loom-server loom migrate --dry-run --strict    # what a boot would apply; exit 1 on ledger drift
```

`loom up` waits for `/v1/health` (up to `--timeout`, default 300 s), mints a
writer token when auth is on, and prints the dashboard URL and first-call
snippets; `--no-build` reuses the cached image and a stack that already answers
health is left alone unless you pass `--rebuild`. `loom doctor` exits 1 on any
failing check. `loom serve` runs the control plane under uvicorn for local use
(the image starts it through `scripts/serve.sh`). Migrations and upgrades are covered in
[Upgrades](../operations/upgrades.md); health checks in
[Monitoring](../operations/monitoring.md).

### Tokens

```bash
# A writer token for one namespace, valid 30 days, printed on stdout
docker exec loom-server loom mint-token --subject my-bot --org dev \
  --namespaces local --roles writer --ttl-days 30

# An org admin's token, for an account that already is one (Users → Make org admin, org.admin.add)
docker exec loom-server loom mint-token --subject oz@example.com --org acme \
  --namespaces '*' --roles org_admin --ttl-days 30

# A scoped token: per-namespace roles, in read-priority order
loom mint-token --subject triage --org acme \
  --namespace-role priv=admin --namespace-role pub=viewer --json

# Retire one token, or every token of a subject in an org issued before an instant
docker exec loom-server loom revoke-token --jti <jti> --reason "leaked"
docker exec loom-server loom revoke-token --subject lee --org acme \
  --issued-before 2030-01-01T00:00:00Z
```

A permanent revocation cannot be given an expiry or narrowed to restore tokens
retired before it. Choose a cutoff at or after its existing cutoff, or the
permanent revocation time plus the token clock-skew allowance.

`--save` writes the token to `~/.loom/token` (or a path you give) instead of
printing it. Without `--ttl-days` the token has no expiry and can only be
retired with `loom revoke-token`. `--read-scope own_user` limits reads to the
`user_id` each request names; `--consumer NAME` binds the
[consumer tag](http-api.md#the-consumer-tag) to the credential. See
[Tokens and grants](../guides/tokens-and-grants.md).

### Check what your bots call

```bash
# In CI: exits 1 when a bot calls an experimental op at run time with no disposition
loom contracts check --census deploy/consumer-census.yaml

# Before and after a bot's cutover: what each bot called in the last 14 days
docker exec loom-server loom contracts report --census /etc/loom/consumer-census.yaml
```

A consumer census lists each of a deployment's bots and the ops it calls, with why each
call keeps working across releases. `contracts check` reads the file alone, against the ops
of the installed build, so it runs in the deployment's CI with no connection. `contracts
report` also reads each bot's calls from the ledger and exits 1 when a bot marked
`migrated` called an experimental op its census does not cover, and 2 when a bot is not
registered in the org its census names or the bot registry or the ledger cannot be read.
The format, the findings and the report's columns are in
[Consumer census](operations.md#consumer-census).

### Connect a client

```bash
loom install --client cursor --token "$LOOM_API_KEY" --server-url https://loom.example.com
loom install --client claude-code --toolset coding+tracker --dry-run
loom init --agent triage-bot --server-url https://loom.example.com   # self-signup: a namespace + token
```

`loom install` writes the MCP server entry into a client's config (or runs
`claude mcp add` / `codex mcp add`); with no `--client` it wires every
supported client it finds. For `cursor`, `copilot`, `gemini` and `opencode` named with
`--client` it also installs Loom's [code hook](../guides/code-hook-in-other-clients.md)
unless `--no-hook`. Without `--client` it asks on a terminal, otherwise prints the command
that adds the hook, and `--hook` installs it without asking. See
[MCP clients](../features/integrations/mcp-clients.md).
`loom init` saves the token to `~/.loom/token` and the server, org and namespace
to `~/.loom/config.json`, the file the client commands and the plugin hooks read.

`loom memory-search` prints each hit's key and excerpt. The excerpt opens with the
label `loom_search` prints for the hit, such as `(undecided, said=assistant)` for an idea
nobody decided or `(out of date: PR #4127 merged 2026-12-09)`, and a section with a label
opens with one legend line that explains it. Under a definition whose name
another live definition of the namespace holds with different text it prints each
other definition as an item with its own writer, `- [<other key> by=<writer>] <lead> <text>`,
the text on one line of at most 160 characters, ending with `…` when it was cut. When a
disputed definition's dispute object reads `incomplete`, the last printed of the
definitions that share a key with it ends with
`(disputed: the definitions of this name may not all be shown in full)`
([reading the memory section](../features/unified-search.md#reading-the-memory-section)).
The excerpt of a memory whose linked code changed, is gone or moved ends with a note, such
as `(its code changed since it was written, commit 4be1c22d0e: check before relying on it)`,
which the cut of a long excerpt never drops. A search with no hit prints the server's
sentence on where it looked (`Nothing found. Searched: support, nothing else.`), or
`(no hits)` when the server sends none. `--json-agent` carries each hit's `use_guidance` as
served, `stage` and `said_by` on an undecided hit, `event` on an out-of-date one,
`code_state` and `code_changed_since` on one whose code is `changed`, `unresolved` or
`missing`, and `fact_scope_label` on one kept for a session, a branch or a person.

### Re-embed after changing the embedder

```bash
docker exec loom-server loom reembed --dry-run          # count rows whose embedding_model is not the configured one
docker exec loom-server loom reembed --namespace support
docker exec loom-server loom reembed --delete-old        # re-embed, then delete the off-model rows
```

Loom never re-embeds on its own: after changing `LOOM_EMBEDDING_MODEL`, run
`loom reembed`. It regenerates vectors from stored content and keeps every
other column. `--in-database <named collection>` embeds inside ClickHouse with
`aiEmbed` as one `INSERT … SELECT` per table, refused
while a customer or identity header is set or the inference gateway is required;
`--resume` continues after the row a previous run's `resume:` line names. See
[Maintenance](../operations/maintenance.md).

### Index a repository

```bash
docker exec loom-workers loom code init --org acme --namespace code-myrepo
docker exec loom-workers loom code backfill --org acme --namespace code-myrepo --embed
docker exec loom-workers loom code stats --org acme --namespace code-myrepo
```

`code backfill` is resumable. `--phase index` parses, chunks and derives
symbols and edges; `--phase embed` fills pending vectors; `--embed` does both
in one run. It refuses to embed with the fake embedder unless you pass
`--allow-fake-embedder` (development only), and exits 2 before indexing when the
embedding provider refuses the credentials. `--org` and `--namespace` default
to `LOOM_CODE_ORG` and `LOOM_CODE_NAMESPACE`. The full procedure, the compiler
tier and the PR-history backfills are in
[Code index operations](../operations/code-index-operations.md).

### Decisions in a pull request

```bash
loom pr decisions             # the open PR of this checkout's branch: a dry run
loom pr decisions 42 --raw    # PR 42, with the block's Markdown too
loom pr decisions 42 --repo github.com/acme/shop --apply --expect 9c1e04b7aa21
```

`loom pr decisions` prints the Loom decisions block of a PR's description, which
[`decision.pr_block`](../features/tasks-and-decisions.md#decisions-in-pull-requests)
renders from the decisions of the runs behind the PR. The repository is `--repo`
(`host/owner/name`), else gh's default repository of a checkout of a github.com
repository, which a fork's checkout sets to its upstream, else the checkout's origin. On
github.com, gh reads the PR: the one named, else the open PR of the checkout's branch
pushed to its push remote (its origin unless git names another), since a PR from another
fork may have a branch of the same name.
The runs are the PR's linked runs and the one `--run` names in `--namespace` (default:
the token's); with neither, your runs on the PR's head branch.

A dry run, the default, prints the decisions with their dashboard links, the block as
reviewers read it, what applying adds and removes, and the command that applies the
block. That command adds `--apply` and `--expect` with the block's hash: it writes the
description with `gh pr edit` only while the block is still the one shown, so on a public
repository the dry run is what a person approves. A block someone edited by hand is
shown with a diff and replaced only with `--overwrite`. Text outside the block never
changes, and a block already current is not written again. With no open PR for the
branch, or on a host other than github.com (Forgejo included), the command prints the
block to paste and `--apply` exits 1. `--json` prints the server's answer.

When `--apply` writes the block, finds it current or finds nothing to add, the command
stores the block's `offer_hash` for the PR in `~/.loom/pr-decisions.json`, which the coding
plugins read so they offer a PR's block once per change; a run with `--run` stores nothing.
Entries older than 90 days are dropped.

The exit code:

- 0: the block is shown, applied or already current, or there is nothing to add: the runs
  recorded no current decision, or every decision is kept private. A private one is named
  with the `loom memory apply-everywhere` command that lets it in. Also 0, with the line
  `PR decisions blocks are off for <owner/name> (set by its maintainers).` and no write,
  when the repository's maintainers turned its decisions blocks off.
- 1: nothing is written: no run is linked or found on the branch, the repository's
  decisions blocks switch or a part of the decisions could not be read, the description's
  block is broken or leaves no room, the block changed since the dry run, it was edited by
  hand, or `--apply` has no PR on github.com to write.
- 2: the command could not run: no repository you can read, gh missing or not signed in,
  a failed gh call, no branch to look a PR up by (outside a checkout or on a detached
  HEAD), a PR that gh resolves to another repository, a description that could not be
  handed to gh, a refusal of the server, a server out of reach, or a server that does not
  serve `decision.pr_block`.

### Draft a document from code

```bash
loom docs from-code services/upload --repo acme/shop
loom docs from-code services --tree --repo acme/shop
loom docs from-code src --repo acme/shop --namespace team-arch
```

`loom docs from-code` drafts a cited document of a directory or a file from the code
index with [`code.draft_doc`](../features/code-index/operations.md#draft-a-document-from-code),
held as a draft until a person publishes it. The repository is `--repo`, else the
checkout's origin; the path defaults to the root. The draft goes in the repository's
trunk code namespace, where a maintainer publishes it, unless `--namespace` names a
namespace you write.

```text
$ loom docs from-code services/upload --repo acme/shop
code-doc:services/upload in code-shop  draft 7f3a9c1e  41 facts, 41 citations checked, 0 dropped, purpose from README
Held as a draft; nobody's search returns it until a maintainer of acme/shop publishes it.
Review:  loom docs diff 7f3a9c1e --uri knowledge:code-shop/code-doc:services/upload
Publish: loom docs publish 7f3a9c1e --uri knowledge:code-shop/code-doc:services/upload
```

`--tree` drafts one document per module under the path, 10 a call, then an index page,
and prints a row a document: `drafted`, `unchanged` (nothing changed since its last
draft), `skipped` (a person rejected a draft at the same inputs) or `not drafted` (people
edited it since its last draft). A skipped or edited row prints the command that drafts
that one path anyway, with `--again` or `--replace-edits`; each acts on every document of
a call, and an index page's command runs the whole tree again. The last line is the
command that goes on, with `--resume` and the `--namespace`, `--again` and
`--replace-edits` given, after how many modules are left (the count ends in `+` past 2,000
modules) or why the call stopped: a drafts cap. One line follows for each part left out,
such as a purpose no model wrote over the namespace's daily cost cap. `--json` prints the
server's answer.

The command exits 0 when the server answered, whatever it drafted, and 2 when it could
not run: no repository named outside a checkout, a refusal of the server (the server's
sentence names what to pass or whom to ask), or a server that does not serve
`code.draft_doc`.

### Export and import

```bash
loom export --namespace support --out ./support-okf                # a namespace as a Markdown bundle
loom lint ./support-okf --strict                                   # offline lint; exit 2 on a critical finding or, with --strict, a warning
loom import ./support-okf --namespace support-copy
loom export-actions --format cedar -o loom.cedarschema             # the registry as a policy schema
```

`loom export` leaves rows with `sensitivity=high`, or with no known sensitivity, out
unless you pass `--include-high`, because a mirror repository is a wider audience
than the namespace's grants. The raw chunks and digests linked to such a row, and raw
text that holds a high shape (a credential, card number, SSN or stated PIN), stay
home with it; `--include-high` releases them, and the server audits each released item.
See [Export memory to Markdown](../features/integrations/okf.md) and
[Exporting the action schema](./mcp.md#exporting-the-action-schema).

### Diagnose and repair

`loom report` prints the bug form's Environment field with the `loom doctor`
output; `--open` opens the form with the versions filled in. `loom reports` is
another command: the queue of reports on memories and documents. `loom drops`
prints the memory ingest drop ledger for a namespace. `loom erasure-re-verify`
re-checks failed erasure sagas and, with `--completed-since`, completed ones.
The backfill and repair commands
(`integrity-repair`, `reconcile-status`, `rechunk`, `lexical-stats-rebuild`, …) and
when to run each are in [Maintenance](../operations/maintenance.md) and
[Troubleshooting](../operations/troubleshooting.md).

## Calling an operation

```text
loom call <op | /path> [name=text ...] [name:=json ...] [--data JSON|@file|-]
          [--org ORG] [--namespace NS] [--method GET|POST] [--run-id ID]
          [--show-request-id] [--server URL] [--profile NAME]
loom call <op> --help
loom call --list [PREFIX]
```

An op name is sent as `POST /v1/<op>` with the org of the token unless `--org`, or an
`org` in the body, gives one. An op that takes a namespace is sent the one `--namespace`
gives, or, with none, the token's default namespace: the one a call that names none lands
in over MCP, which the command asks the server for (`GET /v1/me/default-namespace`) and
names on standard error. It is never the `*` of a claim. A code or tracker op gets no
default, as over MCP: a code op's namespace comes from the code plane, and a tracker op
names its tracker index. A token whose org is `*`, or that names none, acts in the org the
route answers for it unless the call names one, whatever namespace the call names, and the
command names that org on standard error; so do the commands that share the session of
`loom proposals` and `loom curator`, and `loom copy-rule`. Such a token's code op, and its
tracker op whose org is optional, is sent with no org instead, so the server takes the
code plane's (`LOOM_CODE_ORG`), as over MCP; `loom pointers`, `loom catch-up`, `loom why`,
`loom docs from-code` and `loom repo-group` do the same, and so does the repository
listing of `loom docs`, which then reads a repository's documents in the repository's org.
With no token, each of these calls names org `dev`. A token with no default namespace, a
call in an org other than the one the route answers, a server that answers the route 404,
or a token the route refuses 403 (an end user's) sends no namespace, and the command says
on standard error to pass `--namespace`; any other refusal of the route fails the command.
A name the installed SDK's op table lacks is refused (exit 2) with a line that names
`loom call --list` and `loom call /v1/<name>`, or, under an audience, says that route is
refused until the SDK knows the op. A target that starts with `/` is sent as
given, as a GET without a body and a POST with one: its `name=text` is sent as text and
its `name:=json` as a JSON value, and nothing is typed or read from a file. A POST to
`/v1/<op>` of an op the installed SDK knows is sent as `loom call <op>` sends it, but
with the body as given and outside the ambient run `LOOM_AUTO_RUN=1` binds: it carries
the audience, and its answer is checked as below. Under an
audience, `--audience` or `LOOM_AUDIENCE`, a POST to `/v1/<name>` of an op the installed
SDK lacks is refused before any request (exit 2), since no answer of it can be checked
against the audience; `--audience ''` calls it without one.

`--run-id ID` labels an op call with a [run](../features/runs.md#what-is-listed) through
the `X-Loom-Run-Id` header and is refused with a `/path`. `--show-request-id` prints
`request-id: <id>` on standard error after the answer, and after the lines of a call
that failed when the failure carries one: the id a report of the failure names.

A person's act goes only from a person's terminal, since an agent's shell can hold the
person's session. The command asks before it sends one, and without a terminal it sends
nothing, says who must run it and exits 2:

- `memory.change_request_decide`, `knowledge.draft_decide`, `knowledge.composite.approve`
  and `collection.document_rules_set`;
- `namespace.register` that sets `memory_protection`, `protected_prefixes`,
  `document_review` or `classification`, also through `loom namespace set --apply`;
- `knowledge.update_metadata` that sets `protected` or `hidden_visible`, or that confirms a
  document an agent may not change.

The question is a stop in the command, not an authorization: an agent that can run commands
as you acts as you ([protected memories](../features/memory/conflicts-and-refusal.md#protected-memories)).

`loom call memory.set` and `loom call memory.pin` with `only_for=branch`, run in a git
checkout, name its repository and branch in the `X-Loom-Repo` and `X-Loom-Branch` headers,
so the [memory is kept for that branch](../features/memory/writing.md#undecided-or-only-for-this-session-or-branch).
The repository is the `upstream` remote's, else `origin`'s. Where the coding plugin takes it
from elsewhere (`LOOM_REPO_REMOTE`, or a fork without an `upstream` remote that Loom matched
to its upstream), pass the tags `branch:<name>` and `repo:<id>` yourself: a note saved under
another id is not recalled in that checkout. Neither header is sent for a save with a
`branch:` or `repo:` tag of its own, outside a checkout, without such a remote, on a detached
HEAD, or on the default branch (the one `upstream/HEAD` or `origin/HEAD` names, else `main`
or `master`): the server then keeps the memory for the session the call names, or refuses
the call and says which tags to send. A target written as a path (`/v1/memory.set`) sends
neither.

The answer is printed as JSON on standard output. After it, on standard error, comes
`not applied by the server: <field>, ...` for a field the server served the call without.
A field the SDK must see applied (a filter or a confirm the op's
`server/operations/applied_fields.py` entry names) prints no answer: the command prints
`loom call: not applied by this server: <field>; try again after the upgrade`, or, for a
write the server made without it, `...; the server stored the call without it`, and exits 1.
The `loom docs` commands print their own line for such a field and exit 2.
The exit code is 0 when the server answered, 1 when it refused the call or the call
failed (one line `loom call: <message>` and the refusal's detail lines on standard
error), and 2 for a usage error, which is refused before any request. The detail lines
of a [validation refusal](./errors.md#the-error-envelope-over-http) are the errors it
lists, one a line as `<field>: <message>`, then `and <n> more not listed` when the
server left errors out. A refused change of a pinned or protected memory that carries `next`
also prints the command that
[asks a person for the change](../features/memory/conflicts-and-refusal.md#asking-for-a-change):
`to suggest the change instead: loom call memory.suggest_change --data '<json>'`.

### Operation fields

A field's value is typed from the op table of the installed SDK.

| Token                   | Sends                                                                                                                                                                                             |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `name=text`             | A number or a boolean where the field takes only that (`top_k=5`, `explain=true`; the booleans are `true` and `false`), and the text as typed where it takes text (`memory_key=2024` stays text). |
| `name=a name=b`         | One element of a list field for each token (`tags=a tags=b`).                                                                                                                                     |
| `a.b=text`              | A key inside an object (`lines.start=10`).                                                                                                                                                        |
| `name:=json`            | A JSON value, which replaces what the body holds there.                                                                                                                                           |
| `name=@file`, `name=@-` | The text of a file, less one trailing newline, or of standard input, which one field or `--data -` may read.                                                                                      |
| `name:=@file`           | The JSON a file holds.                                                                                                                                                                            |

A text that starts with `@` is written as JSON, `name:='"@x"'`. A text another program
supplies goes in as `name:=` JSON or in `--data`, never as `name=$TEXT`. `--data` is the
body the fields are applied to: a field wins over it and a list field appends to its list.

Refused before any request (exit 2): a name the op lacks, a field that is not a list
given twice, and text where the field takes a number, a boolean or JSON. The message for
an unknown name names the nearest field; a field the installed SDK does not know goes in
`--data`, or the call goes through `loom call /v1/<op>`. The values a field allows are
printed by the op's help and checked by the server, not by the command.

A named command whose row in the [table](#commands) ends with the fields of an operation
takes these tokens for that operation, after its own arguments, and refuses a field that
one of its own arguments or flags already sets.

`loom call <op> --help` prints the op's section of the
[operations reference](./operations.md) as the server serves it. When the server does not
serve that section, the command prints the fields the installed SDK knows (how each is
written, its type, `required`, its values) with the role the op needs and its maturity, or
`contract <n> (<maturity>)` once the op's schema is pinned, and the reason on standard
error. `loom call --list [PREFIX]` prints the server's operations with the role each needs
and marks one the installed SDK lacks with the route to call it by, or, under an audience,
as not callable by its route; when the server's list
cannot be read it prints the installed table, with one line on standard error. Neither
exits 1: a server that cannot be asked gives the installed table, exit 0.
`loom call <name> --help` for a name the installed SDK lacks, where the server serves no
reference for it, is exit 2.

Identity decisions have no verb of their own: `loom call` reaches
[`entity.decide`](operations/entity.md#entitydecide) and
[`entity.history`](operations/entity.md#entityhistory). A decision is previewed first: the
dry run, the default, takes no reason and writes nothing; the commit sends the reason and
`dry_run:=false`. Every example names `--namespace`, since without it `loom call` uses the
token's default namespace, and sends a value that is not text as JSON with `:=`.

```bash
loom call entity.decide --namespace NS decision=same entity=billing-svc other=payments-ledger keep=other
loom call entity.decide --namespace NS decision=same entity=billing-svc other=payments-ledger \
  keep=other reason="the service was renamed" dry_run:=false
loom call entity.decide --namespace NS decision=revoke decision_id=ID reason="joined by mistake" dry_run:=false
loom call entity.history --namespace NS entity=billing-svc decided_by=person
```

## Reading the table

Each row is one command or subcommand: its full invocation, the first sentence
of its help text, and its arguments. Positional arguments are shown as
`<name>`; options by their long form, or the short one where an option has no
other. A cell that ends with `name=value` fields of an operation means the
command also takes that operation's fields, as
[Operation fields](#operation-fields) describes. `loom <command> --help` prints
the full text, defaults and choices. The generator
(`scripts/codegen/docs_reference.py`, `render_cli`) reads the committed parser
snapshot `tests/unit/snapshots/cli_tree.json`: the server package's tree with
the SDK's commands in place of their one-line entries.
`tests/unit/test_cli_surface_snapshot.py` keeps that snapshot and
`tests/unit/snapshots/cli_help.json` equal to the live parsers, so a change to
a parser or a help text of either package fails CI until both snapshots and
this page are regenerated:

```bash
LOOM_UPDATE_CLI_SNAPSHOT=1 python -m pytest tests/unit/test_cli_surface_snapshot.py
python scripts/codegen/docs_reference.py
```

## Commands

<!-- BEGIN GENERATED: cli -->
<!-- Generated by `python scripts/codegen/docs_reference.py`; edit the source, not this region. -->
<!-- prettier-ignore-start -->

| Command | Summary | Arguments and flags |
| --- | --- | --- |
| `loom compliance` | Export an org's evidence pack and verify a pack offline; remove namespaces from the labels of a target's labelled rows, or mark a run's Declared complete writes reviewed, after a dry run (loom… |  |
| `loom compliance export` | write the org's evidence pack for a window to a file | `--from`, `--to`, `--sections`, `--read-rows`, `--out`, `--check`, `--json`, `--org`, `--server`, `--profile` |
| `loom compliance verify` | check a pack offline: its signature, manifest and every file | `<PACK>`, `--trusted-key` |
| `loom compliance declassify` | remove namespaces from the labels of a target's selected rows | `--namespace`, `--item`, `--run`, `--filter`, `--drop`, `--reviewed`, `--reason`, `--dry-run`, `--confirm`, `--json`, `--org`, `--server`, `--profile` |
| `loom compliance verify-chain` | Recount every audit checkpoint window of a range (the audit rows and the read receipts), check each signed note and link, and recompute every audit row's hash; one state per window, never a count or… | `--from`, `--to`, `--all`, `--json`, `--journal` |
| `loom login` | Sign in to a Loom server on any browser with a one-time code. | `--profile`, `--server`, `--no-browser`, `--org`, `--wait` |
| `loom logout` | End the stored session on the server and forget it here. | `--profile` |
| `loom whoami` | Show who the server verifies you as, with the credential a call sends. | `--profile`, `--server`, `--on-behalf-of`, `--audience` |
| `loom call` | Call any operation or API route with the stored session (`loom call --help`). | `--profile`, `--server`, `<target>`, `<fields>`, `--data`, `--org`, `--audience`, `--namespace`, `--method`, `--run-id`, `--show-request-id`, `--list` |
| `loom token` | Make, list and revoke your own tokens for CI and agents (`loom token --help`). |  |
| `loom token create` | a token that reads everything you belong to, or only the namespaces named | `--profile`, `--server`, `--name`, `--namespace-role`, `--namespace`, `--saves-to`, `--ttl-days`, `--toolset`, `--personal`, `--no-live-accounts` |
| `loom token list` | the tokens you made | `--profile`, `--server` |
| `loom token revoke` | end a token now | `--profile`, `--server`, `--name` |
| `loom connect` | Print the dashboard link to connect your own Google, Notion or Linear account. | `<provider>`, `--profile`, `--server` |
| `loom pointers` | Print the code pointer block for the task prompt on standard input. | `--namespace`, `--org`, `--top-k`, `--checkout-prefix`, `--server`, `--profile` |
| `loom curator` | Report what in a namespace needs a person, ask a model about chosen proposals, set its curator mode and name its reminders inbox (`loom curator --help`). |  |
| `loom curator run` | preview a team review or apply the changes you selected | `--namespace`, `--prefix`, `--merges-only`, `--weekly`, `--questions`, `--post`, `--json`, `--choose`, `--plan`, `--recover`, `--apply`, `--dry-run`, `--org`, `--server`, `--profile` |
| `loom curator status` | the proposal queue, the facts that need a second look and the startup budget | `--namespace`, `--section`, `--limit`, `--json`, `--org`, `--server`, `--profile` |
| `loom curator opinions` | ask the deployment's model for its opinion on chosen pending proposals | `<KEY>`, `--id`, `--namespace`, `--apply`, `--dry-run`, `--json`, `--org`, `--server`, `--profile` |
| `loom curator mode` | set whether the curator's scheduled pass reads the namespace | `<mode>`, `--namespace`, `--apply`, `--dry-run`, `--org`, `--server`, `--profile` |
| `loom curator reminders` | name the task inbox that receives the namespace's weekly reminder, or turn it off | `--namespace`, `--inbox`, `--off`, `--apply`, `--dry-run`, `--org`, `--server`, `--profile` |
| `loom skill` | List and read the server's skills, check a skill folder, save one as a draft, publish, reject, archive or delete it, write a published skill to a folder, report which revisions were fetched, and fork… |  |
| `loom skill list` | list the skills the server holds | `--namespace`, `--scope`, `--kind`, `--query`, `--state`, `--open-drafts`, `--limit`, `--org`, `--json`, `--server`, `--profile` |
| `loom skill show` | print one skill: its notice, SKILL.md and files | `<skill>`, `--builtin`, `--files`, `--revision`, `--history`, `--evidence`, `--path`, `--org`, `--json`, `--server`, `--profile` |
| `loom skill check` | check a folder and list the operations it names | `<dir>`, `--namespace`, `--org`, `--json`, `--server`, `--profile` |
| `loom skill save` | save a folder as a namespace's next draft | `<dir>`, `--namespace`, `--from-memory`, `--name`, `--description`, `--expected-revision`, `--note`, `--source-repo`, `--source-path`, `--source-commit`, `--source-class`, `--evidence`, `--apply`, `--org`, `--json`, `--server`, `--profile` |
| `loom skill delete` | delete a revision or a whole skill | `<skill>`, `--revision`, `--apply`, `--org`, `--json`, `--server`, `--profile` |
| `loom skill diff` | compare two revisions, or a revision and a folder | `<skill>`, `<dir>`, `--from`, `--to`, `--org`, `--json`, `--server`, `--profile` |
| `loom skill publish` | publish a revision to the namespace | `<skill>`, `--revision`, `--sha256`, `--apply`, `--org`, `--json`, `--server`, `--profile` |
| `loom skill reject` | reject the open draft, with the reason | `<skill>`, `--revision`, `--note`, `--apply`, `--org`, `--json`, `--server`, `--profile` |
| `loom skill archive` | stop a skill being served | `<skill>`, `--note`, `--apply`, `--org`, `--json`, `--server`, `--profile` |
| `loom skill pull` | write a published skill to a folder | `<skill>`, `--to`, `--revision`, `--unreviewed`, `--raw`, `--force`, `--org`, `--json`, `--server`, `--profile` |
| `loom skill status` | compare pulled folders with the server | `<dir>`, `--org`, `--json`, `--server`, `--profile` |
| `loom skill usage` | report which revisions were fetched | `<namespace[/name]>`, `--days`, `--by-subject`, `--org`, `--json`, `--server`, `--profile` |
| `loom skill fork` | fork another namespace's skill as a draft | `<skill>`, `--namespace`, `--expected-revision`, `--note`, `--apply`, `--org`, `--json`, `--server`, `--profile` |
| `loom copy-rule` | Preview a namespace's copy rule or run it to propose each new match for review, consent to its schedule, and list a namespace's rules (`loom copy-rule --help`). |  |
| `loom copy-rule save` | save a copy rule from a JSON file: a dry run that says what changes, or the save with --apply | `--from`, `--apply`, `--dry-run`, `--json`, `--namespace`, `--org`, `--server`, `--profile` |
| `loom copy-rule pause` | pause a copy rule: it keeps its revision and its schedule and makes no run | `<rule_id>`, `--json`, `--namespace`, `--org`, `--server`, `--profile` |
| `loom copy-rule resume` | enable a paused copy rule | `<rule_id>`, `--json`, `--namespace`, `--org`, `--server`, `--profile` |
| `loom copy-rule delete` | delete a copy rule with --apply; no memory is deleted | `<rule_id>`, `--apply`, `--dry-run`, `--json`, `--namespace`, `--org`, `--server`, `--profile` |
| `loom copy-rule run` | preview what a copy rule would propose, or propose it with --apply | `<rule_id>`, `--revision`, `--limit`, `--apply`, `--dry-run`, `--json`, `--namespace`, `--org`, `--server`, `--profile` |
| `loom copy-rule schedule` | consent that a copy rule runs unattended at the revision previewed, or turn it off | `<rule_id>`, `--every`, `--revision`, `--off`, `--namespace`, `--org`, `--server`, `--profile` |
| `loom copy-rule list` | list a namespace's copy rules with what each selects, its schedule and its last run | `--json`, `--namespace`, `--org`, `--server`, `--profile` |
| `loom copy-rule runs` | list the namespace's past previews and runs of copy rules, newest first | `--rule`, `--limit`, `--json`, `--namespace`, `--org`, `--server`, `--profile`, `name=value` [fields](#operation-fields) of `audit.list` |
| `loom proposals` | List a namespace's pending proposals, read one whole, accept or reject by the hash of the text that was read, and read or set the namespace's review rule (`loom proposals --help`). |  |
| `loom proposals list` | the pending proposals, one line each | `--namespace`, `--key`, `--prefix`, `--tag`, `--ready`, `--order`, `--limit`, `--cursor`, `--all`, `--mine`, `--count`, `--json`, `--org`, `--server`, `--profile`, `name=value` [fields](#operation-fields) of `memory.proposals` |
| `loom proposals show` | one key's pending proposals whole, with the hash to accept by | `--namespace`, `<KEY>`, `--json`, `--org`, `--server`, `--profile`, `name=value` [fields](#operation-fields) of `memory.proposals` |
| `loom proposals accept` | accept one key by its hash, or each line of a batch file | `--namespace`, `<KEY>`, `--sha256`, `--from`, `--apply`, `--dry-run`, `--json`, `--org`, `--server`, `--profile` |
| `loom proposals reject` | reject one key by its hash, or each line of a batch file | `--namespace`, `<KEY>`, `--sha256`, `--from`, `--reason`, `--apply`, `--dry-run`, `--json`, `--org`, `--server`, `--profile` |
| `loom proposals reopen` | reopen one key by its hash, or each line of a batch file | `--namespace`, `<KEY>`, `--sha256`, `--from`, `--apply`, `--dry-run`, `--json`, `--org`, `--server`, `--profile` |
| `loom proposals review-policy` | print the namespace's review rule, or set it | `--namespace`, `<value>`, `--apply`, `--dry-run`, `--json`, `--org`, `--server`, `--profile` |
| `loom review` | List the decisions of meetings and chat, email and issue threads that wait for review, read one with the quote it was mined from, and confirm, edit, mark wrong or withdraw by the hash of the text you… |  |
| `loom review list` | list the decisions of meetings and threads that wait for a person, newest first | `--namespace`, `--origin`, `--source`, `--source-uri`, `--key`, `--mine`, `--with-check-flags`, `--needs-evidence`, `--window-days`, `--all-dates`, `--marked-wrong`, `--quotes`, `--limit`, `--cursor`, `--json`, `--org`, `--server`, `--profile` |
| `loom review show` | print a decision with its quote, check flags, confirmation and content_sha256 | `<MEMORY_ID>`, `--namespace`, `--save`, `--history`, `--json`, `--org`, `--server`, `--profile` |
| `loom review confirm` | confirm a decision as written, by the hash of the text you read | `<ID>`, `--namespace`, `--sha256`, `--from`, `--note`, `--apply`, `--dry-run`, `--json`, `--org`, `--server`, `--profile` |
| `loom review correct` | edit a decision's outcome, reasoning or alternatives and confirm it, by the hash of the text you read | `--outcome`, `--reasoning`, `--alternative`, `<ID>`, `--namespace`, `--sha256`, `--from`, `--note`, `--apply`, `--dry-run`, `--json`, `--org`, `--server`, `--profile` |
| `loom review reject` | mark a decision wrong, by the hash of the text you read; it leaves search and is not mined again from its quote | `--reason`, `<ID>`, `--namespace`, `--sha256`, `--from`, `--note`, `--apply`, `--dry-run`, `--json`, `--org`, `--server`, `--profile` |
| `loom review withdraw` | withdraw your own confirmation of a decision, or your mark, which reopens it | `<ID>`, `--namespace`, `--note`, `--apply`, `--dry-run`, `--json`, `--org`, `--server`, `--profile` |
| `loom history` | Read what a memory key or a namespace held at another time, or what a run was served, with what the answer covers (`loom history --help`). |  |
| `loom history get` | one key at a record time, about a world time, or at one version | `<MEMORY_KEY>`, `--skill`, `--guide`, `--namespace`, `--agent`, `--user-id`, `--session-id`, `--id`, `--version`, `--known-as-of`, `--as-of`, `--stated-only`, `--json`, `--fail-incomplete`, `--org`, `--server`, `--profile` |
| `loom history list` | the keys a namespace held at a record time or about a world time | `--namespace`, `--agent`, `--user-id`, `--session-id`, `--prefix`, `--type`, `--tag`, `--records`, `--filter`, `--definitions`, `--limit`, `--cursor`, `--all`, `--known-as-of`, `--as-of`, `--stated-only`, `--json`, `--fail-incomplete`, `--org`, `--server`, `--profile` |
| `loom history changes` | the keys that changed between two record times, without their text | `--namespace`, `--since`, `--until`, `--agent`, `--user-id`, `--session-id`, `--kind`, `--limit`, `--cursor`, `--all`, `--json`, `--fail-incomplete`, `--org`, `--server`, `--profile` |
| `loom history search` | search what a namespace held at a record time or about a world time | `<QUERY>`, `--namespace`, `--agent`, `--user-id`, `--session-id`, `--type`, `--tag`, `--top-k`, `--answer`, `--shared`, `--documents`, `--known-as-of`, `--as-of`, `--stated-only`, `--json`, `--fail-incomplete`, `--org`, `--server`, `--profile` |
| `loom history versions` | the revisions of one key, or a diff of two of them | `<MEMORY_KEY>`, `--namespace`, `--agent`, `--user-id`, `--session-id`, `--since`, `--until`, `--limit`, `--cursor`, `--json`, `--diff`, `--org`, `--server`, `--profile` |
| `loom history coverage` | what a read of a namespace at another time can answer for, with no content | `--namespace`, `--known-as-of`, `--as-of`, `--since`, `--until`, `--json`, `--fail-incomplete`, `--org`, `--server`, `--profile` |
| `loom history document` | read a document as it was recorded at a time or at a revision | `<SOURCE_URI>`, `--namespace`, `--known-as-of`, `--revision`, `--revisions`, `--json`, `--fail-incomplete`, `--org`, `--server`, `--profile` |
| `loom history amend` | correct what one key says about a past period, keeping its current text | `<MEMORY_KEY>`, `--namespace`, `--from`, `--to`, `--value`, `--value-file`, `--agent`, `--user-id`, `--session-id`, `--reason`, `--if-match`, `--json`, `--org`, `--server`, `--profile` |
| `loom history run` | what a run was served, as it was then beside what it says now | `<RUN_ID>`, `--namespace`, `--request-id`, `--content`, `--key`, `--also-namespace`, `--served-key`, `--kind`, `--json`, `--fail-incomplete`, `--org`, `--server`, `--profile` |
| `loom history restore` | write an earlier version of one key back as a new version | `<MEMORY_KEY>`, `--namespace`, `--version`, `--agent`, `--user-id`, `--session-id`, `--apply`, `--dry-run`, `--if-match-sha256`, `--json`, `--org`, `--server`, `--profile` |
| `loom history revisions` | the revisions of one item that reads were served, with the runs that read each | `<KEY>`, `--report`, `--limit`, `--namespace`, `--kind`, `--since`, `--until`, `--run-namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom history compare` | two served revisions of one item compared by the runs each was served | `<KEY>`, `<BASELINE>`, `<COMPARED>`, `--namespace`, `--kind`, `--since`, `--until`, `--run-namespace`, `--json`, `--org`, `--server`, `--profile`, `name=value` [fields](#operation-fields) of `run.compare_revisions` |
| `loom corrections` | List a namespace's corrections, read one, cancel an open one, and accept or reject a change plan (`loom corrections --help`). |  |
| `loom corrections list` | the corrections, one line each, newest change first | `--namespace`, `--state`, `--plan-state`, `--interrupted`, `--report`, `--limit`, `--cursor`, `--json`, `--org`, `--server`, `--profile` |
| `loom corrections show` | one correction with its inputs, its change plan and the review calls you may make | `--namespace`, `<CORRECTION_ID>`, `--json`, `--org`, `--server`, `--profile` |
| `loom corrections cancel` | end an open correction, or reject a change plan, with a reason; a dry run without --apply | `--namespace`, `<CORRECTION_ID>`, `--reason`, `--apply`, `--dry-run`, `--json`, `--org`, `--server`, `--profile` |
| `loom corrections accept` | publish a change plan's items as your own memory writes; a dry run without --apply | `--namespace`, `<CORRECTION_ID>`, `--sha256`, `--apply`, `--dry-run`, `--json`, `--org`, `--server`, `--profile` |
| `loom reports` | List a namespace's reports on memories and documents, read, file and settle one, and ask to remove a meeting or thread (`loom reports --help`; `loom report` prints a bug report about Loom itself). |  |
| `loom reports list` | the reports, one line each, or the reported revisions | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--state`, `--kind`, `--mine`, `--filed-by-me`, `--limit`, `name=value` [fields](#operation-fields) of `knowledge.reports.list` |
| `loom reports show` | one report with its words, evidence and version | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<REPORT_ID>` |
| `loom reports take` | assign a report to yourself | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<REPORT_ID>`, `--reason` |
| `loom reports release` | put a taken report back in the queue | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<REPORT_ID>`, `--reason` |
| `loom reports ask-evidence` | ask the reporter for evidence, with a reason | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<REPORT_ID>`, `--reason` |
| `loom reports resolve` | resolve a report with the revision or the item that settles it | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<REPORT_ID>`, `--reason`, `--revision`, `--resolution-kind`, `--resolution-key`, `--resolution-agent`, `--related`, `--removal`, `--removal-ref` |
| `loom reports dismiss` | dismiss a report, with a reason | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<REPORT_ID>`, `--reason` |
| `loom reports reopen` | reopen a resolved or dismissed report, with a reason | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<REPORT_ID>`, `--reason` |
| `loom reports evidence` | add references to a report you filed | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<REPORT_ID>`, `--run`, `--ref` |
| `loom reports file` | file a report on a memory, a document or missing knowledge | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--kind`, `--target-kind`, `--target-key`, `--problem`, `--suggest`, `name=value` [fields](#operation-fields) of `knowledge.reports.submit` |
| `loom reports request-removal` | ask the namespace's admins to remove a meeting, a thread, a page or your words in it | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--document`, `--memory-id`, `--remove`, `--note` |
| `loom worklist` | Print what waits for a person's decision in a namespace, by kind, and one kind's rows (`loom worklist --help`). | `--namespace`, `--verbose`, `--kind`, `--upstream`, `--limit`, `--window-days`, `--json`, `--org`, `--server`, `--profile` |
| `loom holds` | Place, change, list, read and release a namespace's legal holds, with what each covers and what a release lets run (`loom holds --help`). |  |
| `loom holds place` | place a legal hold over sources, repositories and documents | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--reason`, `--source`, `--repository`, `--document`, `--dry-run` |
| `loom holds update` | add or remove targets, or change the matter | `<H-N>`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--add-source`, `--remove-source`, `--add-repository`, `--remove-repository`, `--add-document`, `--remove-document`, `--reason`, `--dry-run`, `--confirm`, `--preview-sha256` |
| `loom holds release` | release a legal hold | `<H-N>`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--dry-run`, `--confirm`, `--preview-sha256` |
| `loom holds show` | one hold, and its documents with --documents | `<H-N>`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--documents`, `--waiting`, `--if-removed-source`, `--if-removed-repository`, `--if-removed-document`, `--limit`, `--cursor` |
| `loom holds list` | the namespace's legal holds | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--all-namespaces`, `--include-released`, `--limit`, `--cursor` |
| `loom audit` | Check whether and why one document was deleted, and print a team vocabulary term's history (`loom audit --help`). |  |
| `loom audit document` | whether and why one document was deleted | `<ADDRESS_OR_LINK>`, `--namespace`, `--source`, `--day`, `--json`, `--org`, `--server`, `--profile` |
| `loom audit term` | the history of one team vocabulary term | `<NAME>`, `--kind`, `--namespace`, `--scope`, `--limit`, `--json`, `--org`, `--server`, `--profile` |
| `loom erasure` | Erase what is filed under a user id or namespaces; preview one person's words and items across a namespace's sources, with the accounts matched, what could not be checked, names they may appear under… |  |
| `loom erasure speaker` | a person's words and items across sources |  |
| `loom erasure speaker preview` | list where the person's words are | `--namespace`, `--all-namespaces`, `--unchecked-from`, `--email`, `--slack-user-id`, `--speaker-name`, `--upstream-id`, `--leave-out-slack-user-id`, `--from-preview`, `--skip-document`, `--add-rows`, `--limit`, `--save`, `--json`, `--org`, `--server`, `--profile` |
| `loom erasure speaker erase` | erase what a saved preview answered (admins of its namespaces) | `--preview-file`, `--confirm`, `--delete-naming-decisions`, `--keep-title`, `--leave-mirror`, `--no-retitle-later`, `--reference`, `--requester`, `--report`, `--keep-preview`, `--org`, `--server`, `--profile` |
| `loom erasure speaker export` | what a saved preview found of the person, as one JSON file | `--preview-file`, `--requester`, `--out`, `--section-limit`, `--json`, `--org`, `--server`, `--profile` |
| `loom erasure request` | erase what is filed under a user id, or one or more namespaces | `--user-id`, `--namespace`, `--requester`, `--reference`, `--confirm`, `--json`, `--org`, `--server`, `--profile` |
| `loom erasure export` | what Loom holds for a user id or namespaces, as one JSON file | `--user-id`, `--namespace`, `--requester`, `--out`, `--section-limit`, `--json`, `--org`, `--server`, `--profile` |
| `loom erasure status` | one erasure: what it did and what is left | `<ERASURE_ID>`, `--json`, `--org`, `--server`, `--profile` |
| `loom erasure list` | recent erasures, newest first | `--email`, `--status`, `--limit`, `--json`, `--org`, `--server`, `--profile` |
| `loom erasure suppressions` | the words speaker erasures keep out of later syncs (namespace admins) |  |
| `loom erasure suppressions list` | the namespace's entries, newest first | `--namespace`, `--email`, `--limit`, `--cursor`, `--json`, `--org`, `--server`, `--profile` |
| `loom erasure suppressions remove` | let this person's turns back into later syncs, or with --address one document | `<ID>`, `--namespace`, `--address`, `--confirm`, `--org`, `--server`, `--profile` |
| `loom sources` | Read and change one source's retention and exclusion rules, previewed and confirmed, turn a Zoom source's recording links on or off, and print the catalogue's cards with their lint findings… |  |
| `loom sources retention` | change one source's retention | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--retention-days`, `--no-retention`, `--retention-scope`, `--dry-run`, `--confirm`, `--preview-sha256`, `--cancel-pending`, `--follow-store`, `--no-follow-store`, `--check-store`, `--backfill-days`, `--backfill-all` |
| `loom sources show` | print one source's retention | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom sources links` | turn a Zoom source's recording links on or off | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--on`, `--off`, `--confirm` |
| `loom sources optout-reaction` | set or clear a Slack source's opt-out reaction | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--reaction`, `--clear`, `--confirm` |
| `loom sources rules` | one source's exclusion rules |  |
| `loom sources rules list` | list the source's exclusion rules | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom sources rules add` | preview and add one exclusion rule | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--title-contains`, `--email`, `--slack-user-id`, `--speaker-name`, `--meeting`, `--occurrence`, `--thread`, `--document`, `--author`, `--non-human`, `--label`, `--container`, `--path-prefix`, `--min-length`, `--on`, `--tz`, `--note`, `--reason`, `--requester`, `--dry-run`, `--confirm`, `--preview-sha256` |
| `loom sources rules remove` | remove one exclusion rule | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--rule`, `--dry-run`, `--confirm` |
| `loom sources rules cancel` | stop a rule's pending deletion | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--cancel-pending` |
| `loom sources held` | list a source's held values; release or purge one | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--release`, `--purge`, `--confirm` |
| `loom sources catalog` | print the catalogue's cards and, with --lint, their findings | `--namespace`, `--source`, `--kind`, `--lint`, `--json`, `--org`, `--server`, `--profile` |
| `loom live` | Connect a live source, approve its spec by digest, check, rotate and remove it, and run one of its named operations (`loom live --help`). |  |
| `loom live source` | register, approve, check, list, rotate and remove a live source |  |
| `loom live source add` | register or change a live source | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--engine`, `--tier`, `--tier-override-reason`, `--credential-file`, `--credential-env`, `--credential`, `name=value` [fields](#operation-fields) of `live.source.add` |
| `loom live source set-spec` | store a spec for approval | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--spec-file`, `name=value` [fields](#operation-fields) of `live.source.set_spec` |
| `loom live source approve` | approve the pending spec by its digest | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--digest` |
| `loom live source check` | run the checklist again | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom live source list` | list the namespace's live sources | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `name=value` [fields](#operation-fields) of `live.source.list` |
| `loom live source rotate` | replace the credential | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--credential-file`, `--credential-env`, `--credential`, `name=value` [fields](#operation-fields) of `live.source.rotate` |
| `loom live source remove` | remove a live source | `--name`, `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--confirm` |
| `loom live catalogue` | confirm a held partition of a live source's entity catalogue |  |
| `loom live catalogue confirm` | review and confirm a held partition | `--name`, `--operation`, `--partition`, `--preview-sha256`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom live query` | run one named operation of a live source | `<address>`, `<PARAM>`, `--calls-json`, `--estimate-only`, `--max-rows`, `--max-age-s`, `--json`, `--org`, `--server`, `--profile` |
| `loom memory` | Write, read and search memories (`loom memory set\|get\|search`, as `loom call memory.set\|get\|search`); preview one change over a set of memories and apply a plan file; preview the merges of an agent's… |  |
| `loom memory set` | write one memory: KEY VALUE [name=value ...] (`loom call memory.set`) |  |
| `loom memory get` | read one memory: KEY [name=value ...] (`loom call memory.get`) |  |
| `loom memory search` | search memories: QUERY [name=value ...] (`loom call memory.search`) |  |
| `loom memory consolidate` | preview the merges of an agent's near-duplicates to a file, or merge the clusters named by hash | `--namespace`, `--agent`, `--user-id`, `--out`, `--apply`, `--only`, `--limit`, `--min-age-seconds`, `--similarity-threshold`, `--json`, `--org`, `--server`, `--profile` |
| `loom memory apply-everywhere` | make a memory kept for one session, branch or person apply everywhere, or undo that | `<TARGET>`, `--undo`, `--namespace`, `--agent`, `--user-id`, `--session-id`, `--json`, `--org`, `--server`, `--profile` |
| `loom memory user-corrections` | list, dismiss and undecline user corrections |  |
| `loom memory user-corrections list` | the namespace's totals and your corrections | `--all`, `--weeks`, `--dismissed`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom memory user-corrections dismiss` | dismiss a correction, or a memory's | `<EVENT_ID\|MEMORY_KEY>`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom memory user-corrections undecline` | have a declined offer made again | `<SUBJECT\|OFFER_ID>`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom memory chain` | print what a memory rests on, or what rests on it, one sentence per edge | `<key>`, `--impact`, `--both`, `--depth`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom memory health` | print a namespace's memory health report, or with --out-of-date its out-of-date memories | `--namespace`, `--window-days`, `--out-of-date`, `--json`, `--org`, `--server`, `--profile`, `name=value` [fields](#operation-fields) of `memory.health` |
| `loom memory consolidations` | list a namespace's consolidation runs, newest first | `--namespace`, `--limit`, `--json`, `--org`, `--server`, `--profile` |
| `loom memory extractions` | list a namespace's deferred extraction batches, newest first | `--namespace`, `--status`, `--limit`, `--json`, `--org`, `--server`, `--profile`, `name=value` [fields](#operation-fields) of `memory.extraction_status` |
| `loom memory prune` | list the memories to consider removing and why; with --apply, expire one group or lower its confidence | `--namespace`, `--group`, `--demote`, `--apply`, `--json`, `--org`, `--server`, `--profile` |
| `loom memory copy` | write a live copy of a memory into another namespace now, with no review | `<KEY>`, `--namespace`, `--to`, `--as`, `--reason`, `--agent`, `--user-id`, `--session-id`, `--json`, `--org`, `--server`, `--profile` |
| `loom memory import` | import a memory store exported as JSON lines in batches of 200: --dry-run previews, --resume continues a stopped import | `--namespace`, `--agent`, `--user-id`, `--file`, `--dry-run`, `--resume`, `--checkpoint`, `--json`, `--org`, `--server`, `--profile` |
| `loom memory apply` | preview one change over a set of memories to a plan file, or apply a plan file | `--namespace`, `--agent`, `--action`, `--reason`, `--key`, `--query`, `--min-score`, `--tag`, `--any-tag`, `--type`, `--key-prefix`, `--created-before`, `--created-after`, `--confidence-lte`, `--source-trace`, `--pinned`, `--verified`, `--has-files`, `--limit`, `--expire-ttl-seconds`, `--expire-until`, `--spec`, `--user-id`, `--session-id`, `--out`, `--from`, `--json`, `--apply`, `--dry-run`, `--org`, `--server`, `--profile` |
| `loom namespace` | List the namespaces you reach, show and set a namespace's settings, list and apply its tune drafts, take a namespace up, join one and decide join requests (`loom namespace --help`). |  |
| `loom namespace list` | one line for each namespace you reach, with whether it is in your sessions; --all: every namespace of the org | `--all`, `--json`, `--org`, `--server`, `--profile` |
| `loom namespace show` | print the settings a namespace's row holds | `<NS>`, `--json`, `--org`, `--server`, `--profile` |
| `loom namespace set` | change settings of a registered namespace | `<NS>`, `--apply`, `--dry-run`, `--json`, `--org`, `--server`, `--profile`, `name=value` [fields](#operation-fields) of `namespace.register` |
| `loom namespace tune` | read the drafts of changes to the namespace's settings, and apply chosen ones | `<NS>`, `--out`, `--from`, `--only`, `--reject`, `--apply`, `--dry-run`, `--json`, `--org`, `--server`, `--profile`, `name=value` [fields](#operation-fields) of `namespace.tune` |
| `loom namespace take-up` | record your visit to a namespace | `<NS>`, `--json`, `--org`, `--server`, `--profile` |
| `loom namespace join` | join a namespace, or ask its admins for a role | `<NS>`, `--role`, `--json`, `--org`, `--server`, `--profile` |
| `loom namespace requests` | the join requests of the org that wait for you to decide them | `--json`, `--org`, `--server`, `--profile` |
| `loom namespace approve` | approve a join request | `<NS>`, `<SUBJECT>`, `--role`, `--json`, `--org`, `--server`, `--profile` |
| `loom namespace deny` | deny a join request | `<NS>`, `<SUBJECT>`, `--json`, `--org`, `--server`, `--profile` |
| `loom instructions` | Render one instruction file into the files other coding agents read, and check the copies for drift (`loom instructions --help`). |  |
| `loom instructions sync` | write the copies of the source, or check them for drift | `--source`, `--client`, `--apply`, `--dry-run`, `--check`, `--root`, `--json` |
| `loom repo-group` | List, set and delete the repository groups of an org: named sets of code namespaces a maintainer of every member edits (`loom repo-group --help`). |  |
| `loom repo-group list` | one line for each group with a member you read | `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom repo-group set` | create a group, or set or change its members | `<name>`, `--member`, `--add`, `--remove`, `--description`, `--if-version`, `--json`, `--org`, `--server`, `--profile` |
| `loom repo-group delete` | delete a group | `<name>`, `--yes`, `--json`, `--org`, `--server`, `--profile` |
| `loom docs` | Loom's documents from a terminal with the stored session (`loom docs --help`; `loom knowledge`, in the server package, manages their sources and schema checks). |  |
| `loom docs ls` | list a folder: its documents and subfolders | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<prefix>`, `--tag`, `--all-tags`, `--since`, `--until`, `--no-tag`, `--order`, `--in`, `-l` |
| `loom docs cat` | print a document, or a range of its lines or characters | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<address>`, `--lines`, `--chars`, `--reply-chars`, `-n`, `--turns`, `--fresh`, `--include-hidden` |
| `loom docs grep` | print the lines of documents that match a pattern | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<pattern>`, `<prefix>`, `-E`, `-i`, `-C`, `--in`, `--limit`, `--include-hidden` |
| `loom docs search` | find the passages of documents that answer a query, best first | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<QUERY>`, `--top-k`, `--tag`, `--all-tags`, `--since`, `--until`, `--date`, `--folder`, `--source`, `--exact`, `--whole`, `--order`, `--machine-authored`, `--cursor`, `--rerank`, `--reply-chars`, `--page`, `--explain`, `name=value` [fields](#operation-fields) of `knowledge.search` |
| `loom docs stale` | list the sections whose code changed since they were written | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `--repo`, `--mine`, `--by-commit`, `--refresh`, `--cause`, `--limit` |
| `loom docs confirm` | record that a section still holds after the change you read | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<document>`, `--repo`, `--section`, `--document`, `--seen`, `--seen-revision`, `--seen-decision`, `--mark`, `--row`, `--commit`, `--moved`, `--body`, `--returned`, `--note` |
| `loom docs covering` | list the document sections that describe a file or a symbol, nearest first | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<path>`, `--symbol`, `--changed`, `--repo`, `--in`, `--limit` |
| `loom docs check` | check stored documents, or the Markdown files of this checkout before they merge | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<document>`, `--repo`, `--changed`, `--local`, `--codes` |
| `loom docs from-code` | draft a document of a directory or file from the code index (a person publishes it) | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<path>`, `--repo`, `--tree`, `--resume`, `--again`, `--replace-edits` |
| `loom docs enable` | turn a repository's Markdown files into documents (a person, at a terminal) | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `--repo`, `--paths` |
| `loom docs recheck-hidden` | re-extract documents from their stored originals to check them for hidden text | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `--apply`, `--resume` |
| `loom docs drafts` | list the agents' document drafts waiting for review | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `--mine` |
| `loom docs diff` | show what a draft changes against the published revision | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<draft_id>`, `--row`, `--uri` |
| `loom docs publish` | publish a draft (a person, at a terminal) | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<draft_id>`, `--row`, `--uri`, `--note` |
| `loom docs reject` | reject a draft with a note (a person, at a terminal) | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<draft_id>`, `--row`, `--uri`, `--note` |
| `loom docs protect` | let only a person change a document or every document under a prefix (a person, at a terminal) | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<target>`, `--prefix`, `--repo` |
| `loom docs unprotect` | remove a document's or a prefix's protection (a person, at a terminal) | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<target>`, `--prefix`, `--repo` |
| `loom docs review-policy` | show or set whether agents' edits of published documents wait for a person | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<policy>`, `--apply` |
| `loom docs deleted` | list the deleted documents a restore can still bring back | `--namespace`, `--org`, `--audience`, `--server`, `--profile`, `--json`, `<PREFIX>`, `--limit`, `--cursor` |
| `loom agent-use` | Print how coding agents used the code index, one row per repository (`loom agent-use --help`). | `--namespace`, `--repo-group`, `--branch`, `--days`, `--client`, `--json`, `--org`, `--server`, `--profile` |
| `loom rename-plan` | Print the code index's plan to rename a definition, or with `--patch` the whole diff for `git apply` (`loom rename-plan --help`). | `<NAME>`, `<NEW_NAME>`, `--namespace`, `--symbol-id`, `--patch`, `--offset`, `--include-mentions`, `--org`, `--server`, `--profile` |
| `loom lookup` | Print where a name is defined, what calls it, or what a file declares, from the code index of this checkout's repository, one place a line (`loom lookup --help`). |  |
| `loom lookup def` | print where NAME is defined | `<NAME>`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom lookup callers` | print the call sites of NAME | `<NAME>`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom lookup outline` | print the file's declarations | `<PATH>`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom lookup paths` | print up to five ranked file paths | `<QUESTION>`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom lookup preview` | show verified lines or locations in up to three files | `<QUESTION>`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom suites` | List and read a namespace's regression suites, publish one from a file, retire one, dismiss drafts, read or record case results, and draw, label and report on a decision sample (`loom suites --help`). |  |
| `loom suites list` | the suites, one line each | `--namespace`, `--org`, `--server`, `--profile`, `--json` |
| `loom suites show` | one suite: what it covers, its cases and its waiting drafts | `--namespace`, `--org`, `--server`, `--profile`, `<SUITE>`, `--revision`, `--out`, `--json` |
| `loom suites publish` | publish a suite file as the next revision; a dry run without --apply | `--namespace`, `--org`, `--server`, `--profile`, `<FILE>`, `--repin`, `--apply`, `--dry-run`, `--json` |
| `loom suites retire` | publish a suite's cases with nothing covered; a dry run without --apply | `--namespace`, `--org`, `--server`, `--profile`, `<SUITE>`, `--apply`, `--dry-run`, `--json` |
| `loom suites drafts` | dismiss waiting draft cases of a suite |  |
| `loom suites drafts dismiss` | dismiss the waiting drafts named by id; a dry run without --apply | `--namespace`, `--org`, `--server`, `--profile`, `<SUITE>`, `<ID>`, `--apply`, `--dry-run`, `--json` |
| `loom suites results` | how a suite's cases went for one content of a key or document | `--namespace`, `--org`, `--server`, `--profile`, `--key`, `--source-uri`, `--sha256`, `--json` |
| `loom suites submit` | record how a suite's cases went, from a file; a dry run without --apply | `--namespace`, `--org`, `--server`, `--profile`, `<FILE>`, `--apply`, `--dry-run`, `--json` |
| `loom suites decisions` | draw, label and report on a deployment decision stratum |  |
| `loom suites decisions sample` | draw a decision sample, read its progress or close it (knowledge.suites.decision_sample); a draw or a close is a dry run without --apply | `--namespace`, `--org`, `--server`, `--profile`, `--status`, `--close`, `--task`, `--origins`, `--precision`, `--documents`, `--since`, `--until`, `--no-linked`, `--source`, `--seed`, `--apply`, `--dry-run`, `--json` |
| `loom suites decisions label` | claim, read, label and give back sampled items (knowledge.suites.decision_label); a claim, a submit or a release is a dry run without --apply | `--namespace`, `--org`, `--server`, `--profile`, `--task`, `--list`, `--claim`, `--item`, `--precision`, `--submit`, `--release`, `--adjudicate`, `--if-version`, `--apply`, `--dry-run`, `--out`, `--json` |
| `loom suites decisions report` | compute, store and print a task's figures per origin against the gate (knowledge.suites.decision_sample) | `--namespace`, `--org`, `--server`, `--profile`, `--task`, `--json` |
| `loom definitions` | List a namespace's definition drafts and the names whose definitions differ, and record by hash that two both apply or disagree, or withdraw that record (`loom definitions --help`). |  |
| `loom definitions list` | the pending definition drafts, with the live source of each proposed operation | `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom definitions disputes` | the names whose definitions differ, with each definition | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--term` |
| `loom definitions allow` | record that two definitions both apply; a dry run without --apply | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<NAME>`, `--reason`, `--keys`, `--apply`, `--dry-run`, `--sha256`, `--peer-sha256` |
| `loom definitions confirm` | record that two definitions disagree; a dry run without --apply | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<NAME>`, `--reason`, `--keys`, `--apply`, `--dry-run`, `--sha256`, `--peer-sha256` |
| `loom definitions withdraw` | remove a recorded allow or confirmation; a dry run without --apply | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<NAME>`, `--reason`, `--keys`, `--apply`, `--dry-run` |
| `loom ontology` | List, read and edit a namespace's team vocabulary (usage notes, aliases, code refs, parent types, transitive verbs), list its entity types as a tree, follow a transitive relation, confirm stale terms… |  |
| `loom ontology list` | one line per term | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--kind`, `--status`, `--retired`, `--hidden`, `--stale`, `--tree`, `--counts` |
| `loom ontology show` | every field of one term | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<NAME>`, `--kind` |
| `loom ontology set` | add a term or change its fields; a dry run without --apply | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<NAME>`, `--kind`, `--description`, `--usage-notes`, `--code-ref`, `--add-code-ref`, `--remove-code-ref`, `--no-code-refs`, `--alias`, `--add-alias`, `--remove-alias`, `--no-aliases`, `--parent`, `--no-parent`, `--transitive`, `--no-transitive`, `--status`, `--memory-facts`, `--no-memory-facts`, `--inherit-memory-facts`, `--apply`, `--dry-run` |
| `loom ontology stale` | each possibly stale term, what changed and how to confirm it | `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom ontology confirm` | record that a possibly stale term still holds | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<NAME>`, `--kind`, `--seen`, `--note` |
| `loom ontology retire` | retire a term, or reject a pending one; a dry run without --apply | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<NAME>`, `--kind`, `--with-subtypes`, `--detach-subtypes`, `--apply`, `--dry-run` |
| `loom ontology restore` | bring a retired or rejected term back; a dry run without --apply | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<NAME>`, `--kind`, `--apply`, `--dry-run` |
| `loom ontology hide` | turn a seed relation off in the namespace; a dry run without --apply | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<NAME>`, `--kind`, `--apply`, `--dry-run` |
| `loom ontology unhide` | turn a hidden seed relation back on; a dry run without --apply | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<NAME>`, `--kind`, `--apply`, `--dry-run` |
| `loom ontology follow` | drop the namespace's copy of a seed relation's fields; a dry run without --apply | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<NAME>`, `--kind`, `--apply`, `--dry-run` |
| `loom ontology verbs` | verbs facts store that the vocabulary does not hold | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--limit` |
| `loom ontology closure` | what one transitive relation reaches from an entity, with the facts behind each | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<RELATION>`, `--from`, `--direction`, `--max-hops`, `--max-nodes`, `--as-of` |
| `loom ontology try` | what agents are told for a prompt, then a file read | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<PROMPT>`, `--file`, `--repo` |
| `loom ontology export` | the vocabulary as a loom-ontology/1 file | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--format`, `--with-meta`, `--output` |
| `loom ontology apply` | plan a loom-ontology/1 file or a starter; apply it with --apply | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<FILE>`, `--starter`, `--base`, `--create-only`, `--prune`, `--take-file`, `--keep-loom`, `--only`, `--retarget`, `--source`, `--commit`, `--skip-refused`, `--pending`, `--all`, `--apply`, `--dry-run` |
| `loom ontology starters` | the starter vocabularies apply --starter adds | `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom ontology applied` | the version of each file the namespace last applied | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--source` |
| `loom ontology accept` | accept pending terms in one apply; a dry run without --apply | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<NAME>`, `--kind`, `--source`, `--apply`, `--dry-run` |
| `loom facts` | Read a namespace's entity graph under its registered relation names: facts, an entity's neighbours, a walk and a path (`loom facts --help`). |  |
| `loom facts list` | print the facts that match, under the namespace's relation names | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `name=value` [fields](#operation-fields) of `facts.list` |
| `loom facts related` | print an entity's neighbours, strongest first | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `name=value` [fields](#operation-fields) of `facts.related` |
| `loom facts traverse` | print the edges of a walk from one entity | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `name=value` [fields](#operation-fields) of `facts.traverse` |
| `loom facts path` | print the edges of a path between two entities | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `name=value` [fields](#operation-fields) of `facts.path` |
| `loom learnings` | List the candidates that wait for review in a namespace, read one whole, and accept, reject or rewrite it, a curator's draft by the hash of the text read (`loom learnings --help`). |  |
| `loom learnings list` | the candidates of one status, one line each | `--namespace`, `--source-kind`, `--json`, `--org`, `--server`, `--profile`, `--status`, `--limit`, `name=value` [fields](#operation-fields) of `learnings.list` |
| `loom learnings show` | one candidate whole, with its hash and the command that accepts it | `--namespace`, `--source-kind`, `--json`, `--org`, `--server`, `--profile`, `<ID>` |
| `loom learnings accept` | store a pending candidate as a memory or a document | `--namespace`, `--source-kind`, `--json`, `--org`, `--server`, `--profile`, `<ID>`, `--sha256`, `--destination`, `--reason`, `--apply`, `--dry-run` |
| `loom learnings reject` | reject a pending candidate, with a reason | `--namespace`, `--source-kind`, `--json`, `--org`, `--server`, `--profile`, `<ID>`, `--reason`, `--apply`, `--dry-run` |
| `loom learnings rewrite` | store your own text in place of a curator's draft | `--namespace`, `--source-kind`, `--json`, `--org`, `--server`, `--profile`, `<ID>`, `--from`, `--sha256`, `--apply`, `--dry-run` |
| `loom stewardship` | List who answers for a namespace's shared memories and documents, read one with its reviews, assign a steward, and record a review by the hash of the content read (`loom stewardship --help`). |  |
| `loom stewardship list` | the items under stewardship, one line each | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--mine`, `--problems`, `--limit`, `name=value` [fields](#operation-fields) of `stewardship.list` |
| `loom stewardship show` | one item with its reviews and the content to review | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--kind`, `<KEY>`, `--agent` |
| `loom stewardship assign` | name a target's steward, its review interval, or both | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--kind`, `<KEY>`, `--agent`, `--steward`, `--every`, `--apply`, `--dry-run` |
| `loom stewardship review` | record your review of the content you read | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--kind`, `<KEY>`, `--agent`, `--result`, `--sha256`, `--apply`, `--dry-run` |
| `loom tasks` | List the tasks of an inbox or the ones you posted, read one with a weekly reminder's counts, and accept, complete, dismiss or reassign it (`loom tasks --help`). |  |
| `loom tasks list` | the tasks of an inbox or the ones you posted, one line each | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--inbox`, `--posted-by-me`, `--status`, `--all`, `--limit`, `name=value` [fields](#operation-fields) of `task.list` |
| `loom tasks show` | one task, a weekly reminder with its counts as lines | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<TASK_ID>`, `--history` |
| `loom tasks accept` | move a task in triage to todo | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<TASK_ID>`, `--priority`, `--note` |
| `loom tasks complete` | finish a task as done, claiming it first when needed | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<TASK_ID>`, `--outcome`, `--note` |
| `loom tasks dismiss` | close a task as wont_do, with a reason | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<TASK_ID>`, `--reason` |
| `loom tasks reassign` | cancel a task and post its copy to another inbox | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<TASK_ID>`, `--to`, `--reason` |
| `loom tasks inboxes` | the inboxes a namespace owns, one line each | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--everywhere`, `--limit` |
| `loom git-hook` | Add or remove the opt-in Loom-Run commit trailer hook in a repository, and say whether it is installed (`loom git-hook --help`). |  |
| `loom git-hook install` | add the block to the repository's prepare-commit-msg hook | `--path` |
| `loom git-hook uninstall` | remove the block, and the hook when nothing else is left in it | `--path` |
| `loom git-hook status` | say whether the block is installed and whether LOOM_RUN_ID is set | `--path` |
| `loom session` | Print what one coding session cost and which memories it was served, or list sessions (`loom session --help`). |  |
| `loom session show` | print one session: what it cost and which memories it was served | `<ID>`, `--cost`, `--memory`, `--json`, `--org`, `--server`, `--profile` |
| `loom session list` | list your sessions, latest first | `--namespace`, `--branch`, `--limit`, `--json`, `--org`, `--server`, `--profile` |
| `loom runs` | List your active runs and a PR's runs, read one run whole, grade a closed run and retract a run's credit (`loom runs --help`; `loom history run` prints the text a run was served). | `--namespace`, `--repo`, `--state`, `--all`, `--pr`, `--watch`, `--interval`, `--json`, `--org`, `--server`, `--profile` |
| `loom runs list` | the runs, one line each | `--json`, `--org`, `--server`, `--profile`, `--namespace`, `--status`, `--agent`, `--session`, `-q`, `--served-key`, `--served-kind`, `--limit`, `name=value` [fields](#operation-fields) of `run.list` |
| `loom runs show` | one run: its state, code, checks, decisions, grade, the memories it used and those that misled it, and figures | `--json`, `--org`, `--server`, `--profile`, `--namespace`, `<RUN>`, `--served` |
| `loom runs grade` | record whether a closed run's result held up | `--json`, `--org`, `--server`, `--profile`, `--namespace`, `<RUN_ID>`, `<grade>`, `--source`, `--reason`, `--ref` |
| `loom runs retract-credit` | cancel the usage credit of a run or of a window; a dry run without --apply | `--json`, `--org`, `--server`, `--profile`, `--namespace`, `<RUN_ID>`, `--since`, `--until`, `--apply`, `--dry-run` |
| `loom guardrails` | Show, set and clear the extraction rules of an org or a namespace, list, add, remove and sweep the patterns a namespace never saves, and keep outbound screen terms (`loom guardrails --help`). |  |
| `loom guardrails rules` | show, set and clear the extraction rules |  |
| `loom guardrails rules show` | the rules an org or a namespace runs under | `--json`, `--org`, `--server`, `--profile`, `--namespace` |
| `loom guardrails rules set` | replace a scope's rules with the text of a file | `--json`, `--org`, `--server`, `--profile`, `--scope`, `--namespace`, `--from`, `--apply`, `--dry-run` |
| `loom guardrails rules clear` | remove a scope's rules | `--json`, `--org`, `--server`, `--profile`, `--scope`, `--namespace`, `--apply`, `--dry-run` |
| `loom guardrails never-save` | list, add, remove and sweep never-save patterns |  |
| `loom guardrails never-save list` | the patterns that apply to a namespace, newest first | `--json`, `--org`, `--server`, `--profile`, `--namespace`, `--scope` |
| `loom guardrails never-save add` | refuse the writes whose value matches a pattern | `--json`, `--org`, `--server`, `--profile`, `--namespace`, `<PATTERN>`, `--type`, `--reason`, `--scope` |
| `loom guardrails never-save remove` | remove a pattern | `--json`, `--org`, `--server`, `--profile`, `<PATTERN_ID>`, `--namespace`, `--apply`, `--dry-run` |
| `loom guardrails never-save sweep` | delete the stored memories a pattern matches | `--json`, `--org`, `--server`, `--profile`, `<PATTERN_ID>`, `--namespace`, `--apply`, `--dry-run` |
| `loom guardrails screen-terms` | list and set the outbound screen's terms and detector actions |  |
| `loom guardrails screen-terms list` | the org's terms, every page, and the detectors | `--json`, `--org`, `--server`, `--profile`, `--contains`, `--file-format` |
| `loom guardrails screen-terms set` | make the live list equal a file | `--json`, `--org`, `--server`, `--profile`, `--file`, `--action`, `--dry-run` |
| `loom guardrails screen-terms add` | add a term, or the terms of a file | `--json`, `--org`, `--server`, `--profile`, `<TERM>`, `--file`, `--action` |
| `loom guardrails screen-terms remove` | remove a term | `--json`, `--org`, `--server`, `--profile`, `<TERM_OR_ID>` |
| `loom guardrails screen-terms detectors` | set or print each detector's action | `--json`, `--org`, `--server`, `--profile`, `--email`, `--phone`, `--card` |
| `loom why` | Print why lines of a file exist: the merged pull requests that last changed them, the runs behind each and the decisions linked to the file (`loom why --help`). | `<PATH:L1[-L2]>`, `--repo`, `--at`, `--limit-prs`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom pr` | Preview and apply the Loom decisions block of a pull request's description through gh (`loom pr decisions --help`). |  |
| `loom pr decisions` | preview or apply the Loom decisions block of a PR | `<number>`, `--repo`, `--apply`, `--expect`, `--overwrite`, `--raw`, `--run`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom catch-up` | Print what merged in a folder, a file or a symbol since your last catch-up there, with the runs behind each pull request (`loom catch-up --help`). | `<SCOPE>`, `--kind`, `--since`, `--until`, `--repo`, `--remember`, `--limit`, `--namespace`, `--json`, `--org`, `--server`, `--profile` |
| `loom questions` | List the agent questions for you, read one, answer it or dismiss it (`loom questions --help`). | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--all` |
| `loom questions list` | the open questions for you and for anyone (the default) | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `--all` |
| `loom questions show` | one question with its options, status and answer | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<ID>` |
| `loom questions answer` | answer an open question | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<ID>`, `<CHOICE>`, `--text`, `--note` |
| `loom questions dismiss` | close an open question with no answer | `--namespace`, `--json`, `--org`, `--server`, `--profile`, `<ID>`, `--reason` |
| `loom parity` | Replay a baseline system's recorded queries under read-only tokens and report coverage, recall and identifier parity (`loom parity --help`). |  |
| `loom parity run` | replay the recording and write the report | `--recording`, `--map`, `--principal-token`, `--k`, `--classes`, `--as-of`, `--op`, `--sample`, `--seed`, `--identifier-gate`, `--show-queries`, `--server`, `--out`, `--json` |
| `loom scip-upload` | Send a SCIP index or delta built on this host to a code namespace's compiler tier (`loom scip-upload --help`). | `--index`, `--delta`, `--namespace`, `--producer`, `--commit`, `--source-root`, `--part-bytes`, `--wait`, `--org`, `--server`, `--profile` |
| `loom code` | Code intelligence plane operations. |  |
| `loom code init` | Create the bare clone + seed state. | `--org`, `--namespace` |
| `loom code backfill` | Full-tree indexing (resumable). | `--org`, `--namespace`, `--phase`, `--embed`, `--include-poisoned`, `--allow-fake-embedder`, `--no-fetch`, `--limit`, `--commit`, `--paths-file`, `--languages`, `--contract-facets`, `--concurrency`, `--workers`, `--edges-second-pass`, `--no-edges-second-pass`, `--dialect-folder-pass`, `--embedding-model-suffix`, `--context-callees`, `--callers-from` |
| `loom code reconcile` | Content-based staleness check: paths whose chunks predate their last change at the branch head; --heal re-ingests them (watermark untouched). | `--org`, `--namespace`, `--heal`, `--limit`, `--max-commits`, `--no-fetch`, `--show` |
| `loom code compact` | OPTIMIZE ... FINAL a code vector table when its physical copies per key reach --min-ratio, and wait for the merge. | `--table`, `--min-ratio`, `--apply`, `--dry-run`, `--timeout-s` |
| `loom code reembed` | Write the namespace's live chunks under a second embedding model's label: in-database, resumable, no checkout. | `--org`, `--namespace`, `--embedding-model`, `--source-model`, `--prefix`, `--batch` |
| `loom code vector-twin` | Fill a namespace's Matryoshka-prefix twin of the chunk vectors inside ClickHouse: no re-embed, resumable. | `--org`, `--namespace`, `--embedding-model`, `--all-namespaces` |
| `loom code crossref` | SQL/shell test -> implementing C++ reference pass (writes code_test_map method=content_reference; idempotent). | `--org`, `--namespace` |
| `loom code coverage-import` | Import the newest per-test line coverage run of the configured source (writes code_test_map method=coverage and code_coverage_files). | `--org`, `--namespace`, `--dry-run` |
| `loom code export-pairs` | Export (query -> acted-on unit, hard negatives) retrieval pairs from real traffic (trace x outcome join) for embedder/reranker fine-tuning. | `--org`, `--namespace`, `--days`, `--out` |
| `loom code backfill-prs` | Merged-PR history from GitHub, a Forgejo host or the git history. | `--org`, `--namespace`, `--months`, `--max-prs` |
| `loom code repack` | Regenerate context packs for recently merged PRs in the current pack shape. | `--org`, `--namespace`, `--days`, `--limit`, `--dry-run` |
| `loom code describe` | LLM contextual one-liners for top-PageRank chunks. | `--org`, `--namespace`, `--top-pct`, `--limit`, `--max-usd`, `--suffix`, `--prefix`, `--concurrency` |
| `loom code answers-purge` | Tombstone stored code.ask answers. | `--llm-model`, `--all`, `--apply`, `--dry-run`, `--org`, `--namespace` |
| `loom code scip-full` | Full compiler-tier re-index by hand (the code_scip_full worker runs it weekly by default: heals the TU-cap degrades of per-merge deltas and any drift). | `--checkout`, `--jobs`, `--keep-delta`, `--apply-delta`, `--org`, `--namespace` |
| `loom code scip-lock-path` | Print the entry's compiler-tier lock file on this host. | `--org`, `--namespace` |
| `loom code entry-lock` | Run a command under the entry's compiler-tier lock (this host's file and the deployment's lease): exit 75 when another pass holds it, 3 when the lease is lost mid-run (the command is stopped). | `--org`, `--namespace`, `--tier`, `<command>` |
| `loom code forget-tier` | Drop the failing health records of a tier nothing runs any more (its worker off on every instance), on every configured entry or those --org and --namespace name. | `--tier`, `--org`, `--namespace` |
| `loom code scip-delta` | One compiler-tier delta pass (same code as the code_scip_delta worker), by hand: git_head vs scip_commit per configured repo, scip-clang over the changed TUs, apply. |  |
| `loom code entries` | One line per configured repository: org namespace checkout lock-file (the lock path resolved; a manual run takes it through `loom code entry-lock`). |  |
| `loom code warm` | Pre-seed the code.ask answer cache from a question list (one question per line, or JSONL with a 'question' field). | `<file>`, `--org`, `--namespace` |
| `loom code scip-retry` | Reset a failed SCIP batch to pending. | `--org`, `--namespace`, `<batch_id>` |
| `loom code backfill-reviews` | Inline review comments for merged PRs already in code_pr_history that have none stored yet (newest first, one GitHub request per PR). | `--org`, `--namespace`, `--prs` |
| `loom code backfill-assignees` | Fill code_pr_history.assignees (who the repo assigned to review) for merged PRs already stored, walking the newest closed PRs 100 per request. | `--org`, `--namespace`, `--pages` |
| `loom code backfill-items` | Fill code_gh_items (issues + PRs, any state) updated since a date, 100 per request, oldest update first; moves gh_items_cursor. | `--org`, `--namespace`, `--since`, `--pages` |
| `loom code stats` | Watermarks + live row counts. | `--org`, `--namespace` |
| `loom code export-matrix` | Maintenance matrix from merged-PR co-change: 'when this file changes, these usually change too', with evidence, as markdown for an instructions file (AGENTS.md / copilot-instructions.md). | `--org`, `--namespace`, `--prs`, `--min-together`, `--min-conf`, `--max-partners`, `--max-rows`, `--out`, `--json` |
| `loom code lint-instructions` | Agent-instruction files (CLAUDE.md, AGENTS.md, copilot-instructions, .claude/.md, skills) whose path or symbol references no longer resolve at the clone's head, and copies `loom instructions sync`… | `--org`, `--namespace`, `--file`, `--glob`, `--symbols`, `--all`, `--json`, `--fail-on-stale` |
| `loom code ship` | Send this instance's index of an entry to the Loom deployment that serves it (code.paths_ingest), a complete snapshot or a delta from the serving head, and follow it until it is applied. | `--org`, `--namespace`, `--to`, `--complete`, `--paths-file`, `--spool` |
| `loom decisions` | Decision records mined from documents. |  |
| `loom decisions extract` | Mine one knowledge document into decision records: the model reads the document whole (or in windows of whole sections past LOOM_MEMORY_DECISION_EXTRACT_WINDOW_CHARS; a heading over only an image and… | `--org`, `--namespace`, `--source-uri`, `--repo`, `--into`, `--max-per-section`, `--window-chars`, `--apply`, `--dry-run` |
| `loom decisions extract-pr` | Read one merged pull request's description into decision records, as read-back would: its title and description without the Loom decisions block, HTML comments, checkbox lines and CI blocks, at most… | `--org`, `--namespace`, `--pr`, `--apply`, `--dry-run` |
| `loom knowledge` | Knowledge documents, their sources and their schema checks (`loom docs` reaches a server from any terminal with your stored session). |  |
| `loom knowledge sync` | Run one sync pass over a repository namespace's document sources now: list each source's changed files (every file with --full), write the changed ones as documents and retire those a full listing no… | `--org`, `--namespace`, `--source`, `--full` |
| `loom knowledge source` | A namespace's document sources, over a running server. |  |
| `loom knowledge source list` | List the namespace's sources, items and sync state (knowledge.source.list). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--json`, `--progress`, `--unread` |
| `loom knowledge source inspect` | Print one source: its settings, who reads its copies, its sync state, its assignment, its items and documents, its exclusion list, its transcripts' turn times, its mined decisions, its link profile… | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--json` |
| `loom knowledge source check` | Probe a stored source now with its own credential or its owner's connection and print what the probe found; nothing is written but the release of a source whose upstream API was turned off… | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--json` |
| `loom knowledge source locate` | Print where Loom stands on links or stored addresses: each document an entry names, with its source, state, address, reason, rule and the person erasures that keep it out. | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `<ENTRY>`, `--source`, `--json` |
| `loom knowledge source add` | Register a source from links or items (a recording source: meeting ids with --meeting-id, or a --config file that names people to read), probed with the credential before anything is stored; a source… | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--kind`, `--link`, `--item`, `--item-json`, `--exclude-data-source`, `--include`, `--meeting-id`, `--config`, `--recording-links`, `--no-recording-links`, `--credential-file`, `--app-key-file`, `--app-id`, `--installation-id`, `--retention-days`, `--retention-scope`, `--rule-json`, `--follow-store`, `--dry-run`, `--profile-file`, `--no-mining`, `--backfill-days`, `--members-notified`, `--participants-notified`, `--private-repositories-attested`, `--private-channels`, `--audience-attested`, `--private-teams-attested`, `--kind-option`, `--declared-rps`, `--burst`, `--class-rps`, `--tier`, `--tier-override-reason` |
| `loom knowledge source update` | Add and remove a source's items, read a Slack channel again, confirm the notice of its followed channels or change its backfill window, change its file kinds or turn its decision mining on or off… | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--link`, `--item`, `--item-json`, `--exclude-data-source`, `--include`, `--remove-link`, `--remove-item`, `--remove-item-json`, `--read-again`, `--backfill-days`, `--confirm-channel`, `--notice-sha256`, `--config`, `--mining`, `--no-mining`, `--pause`, `--resume`, `--members-notified`, `--participants-notified`, `--private-repositories-attested`, `--description`, `--tag`, `--add-tag`, `--remove-tag`, `--clear-tags`, `--item-description`, `--item-tag`, `--authority`, `--example-json`, `--clear-examples`, `--archived-on`, `--preferred`, `--mailbox`, `--attest-mailbox`, `--withdraw-attestation`, `--acknowledge-wide-credential`, `--kind-option`, `--rolling-days`, `--declared-rps`, `--burst`, `--class-rps`, `--no-rate-budget`, `--recheck-after-s`, `--profile-file`, `--dry-run`, `--apply`, `--json`, `--derivation`, `--tier`, `--tier-override-reason`, `--unfurl-host`, `--unfurl-per-item`, `--unfurl-timeout-s`, `--unfurl-max-chars`, `--unfurl-key-pattern`, `--no-unfurl-key-patterns`, `--no-unfurl` |
| `loom knowledge source rotate` | Replace a source's credential, probed before it is stored; a probe that fails stores nothing (knowledge.source.rotate). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--credential-file`, `--app-key-file`, `--app-id`, `--installation-id` |
| `loom knowledge source sync-now` | Record a request to sync a source and print when its sync pass starts; nothing is fetched on the request (knowledge.source.sync_now). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--full`, `--accept-absent` |
| `loom knowledge source assign` | Assign a source to a worker subject, or change that assignment; who reads the copies is set by --access (knowledge.source.worker_assign, experimental). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--worker-subject`, `--reader`, `--ref`, `--generation`, `--profile-digest`, `--selection`, `--item`, `--changed-since`, `--max-documents`, `--paused`, `--access`, `--permission-lag-bound-s`, `--identity-stream`, `--identity-kind`, `--owner-webhook`, `--derived`, `--shape`, `--mailbox`, `--attest-mailbox`, `--withdraw-attestation`, `--acknowledge-wide-credential`, `--preview-sha256`, `--dry-run` |
| `loom knowledge source remove` | Retire a source: its row goes inactive and its credential is cleared. | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--confirm`, `--delete-documents`, `--reason`, `--requester` |
| `loom knowledge source exclude` | Keep documents of this source out of search: each copy is retired, and the source's sync passes store the document no more. --id is a document's address, its source_uri as… | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--id`, `--remove`, `--reason`, `--requester` |
| `loom knowledge source push` | Read, start, confirm and end the change notifications a source's provider sends; the source keeps polling beside them. |  |
| `loom knowledge source push status` | Print a source's notification setup: its status, its signing scheme, its callback address, its generation, its channels' expiry, the last notification that started a sync and the share of written… | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--json`, `--reveal-challenge` |
| `loom knowledge source push enable` | Start a new notification setup and print its status, the address to give the sender and the next step (knowledge.source.push_configure): signed by the provider's own scheme (source kinds gdrive… | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--json`, `--scheme` |
| `loom knowledge source push confirm` | Activate the pending setup of a notion or linear source, or a Standard Webhooks setup (knowledge.source.push_confirm). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--json`, `--generation`, `--challenge-fingerprint`, `--signing-secret-file` |
| `loom knowledge source push disable` | End a source's notification setup; the source keeps polling (knowledge.source.push_configure). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--json` |
| `loom knowledge source import-archive` | Import a chat source's older history from a workspace export: split it into upload parts, upload them, preview the import and confirm it; --job picks up a job started earlier (waits for its preview… | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `<ARCHIVE>`, `--channel`, `--since`, `--until`, `--dry-run`, `--confirm`, `--job`, `--cancel`, `--undo`, `--wait`, `--json` |
| `loom knowledge source worker-profiles` | List the provisioned source worker profiles and the collection's approval of each (knowledge.source.worker_profiles; experimental; answered only to a call that declares session protection). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--limit`, `--after-json` |
| `loom knowledge source worker-approve` | Set or revoke the collection's approval of one worker profile (knowledge.source.worker_approve; experimental; answered only to a call that declares session protection). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--worker-id`, `--profile-digest`, `--mode`, `--revoke`, `--team-access`, `--expected-generation` |
| `loom knowledge source worker-accounts` | List the worker profiles the collection approves, with your own account on each (knowledge.source.worker_accounts; experimental; answered only to a call that declares session protection). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--limit`, `--after-json` |
| `loom knowledge source worker-enroll` | Link your own worker account to an approved profile (knowledge.source.worker_enroll; experimental; answered only to a call that declares session protection). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--worker-id`, `--profile-digest`, `--connection-id`, `--connection-generation` |
| `loom knowledge source worker-preview` | Check a worker source's selection through your linked account; nothing is written (knowledge.source.worker_preview; experimental; answered only to a call that declares session protection). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--worker-id`, `--profile-digest`, `--connection-id`, `--mode`, `--interval-seconds`, `--team-access`, `--resource`, `--selection-file`, `--replaces`, `--save` |
| `loom knowledge source worker-register` | Register the worker source a preview showed (knowledge.source.worker_register; experimental; answered only to a call that declares session protection). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--worker-id`, `--profile-digest`, `--connection-id`, `--mode`, `--interval-seconds`, `--team-access`, `--resource`, `--selection-file`, `--replaces`, `--preview-file` |
| `loom knowledge source worker-resources` | List or search the resources of your own worker account; nothing is imported (knowledge.source.worker_resources; experimental; answered only to a call that declares session protection). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--worker-id`, `--profile-digest`, `--connection-id`, `--query`, `--cursor`, `--json` |
| `loom knowledge source worker-capabilities` | Show what the server behind your own worker account supports (knowledge.source.worker_capabilities; experimental; answered only to a call that declares session protection). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--worker-id`, `--profile-digest`, `--connection-id`, `--json` |
| `loom knowledge source worker-link` | Link your own enrolled worker account to a team worker source, to read it live (knowledge.source.worker_link; experimental; answered only to a call that declares session protection). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--connection-id` |
| `loom knowledge source worker-unlink` | Unlink your own worker account from a worker source, or, as an administrator, a reader's (knowledge.source.worker_unlink; experimental; answered only to a call that declares session protection). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--reader` |
| `loom knowledge source worker-disconnect` | Disconnect your own worker accounts on a profile; stored copies are kept (knowledge.source.worker_disconnect; experimental; answered only to a call that declares session protection). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--worker-id`, `--profile-digest` |
| `loom knowledge source worker-connect` | Print where to connect your own account, for each profile a person authorizes (knowledge.source.worker_accounts; experimental; answered only to a call that declares session protection). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--limit`, `--after-json` |
| `loom knowledge source live` | Read one selected resource of a worker source now, through your linked account; nothing is stored (knowledge.source.live; experimental; answered only to a call that declares session protection). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--name`, `--resource`, `--json` |
| `loom knowledge source search` | Search up to three connected sources now, beside the namespace's documents, and print each source's hits and what happened to it; nothing is stored (knowledge.search). | `<query>`, `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--source`, `--top-k`, `--json` |
| `loom knowledge vector-search` | A namespace's vector search method per class and scope, over a running server. |  |
| `loom knowledge vector-search status` | Print each vector class's default and, for every class the namespace holds, each scope's method, phase and figures (knowledge.vector_search_status). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--class`, `--json` |
| `loom knowledge vector-search set` | Set the method of one class and scope. | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `<method>`, `--class`, `--scope`, `--apply`, `--json` |
| `loom knowledge schema-checks` | A namespace's schema checks, over a running server. |  |
| `loom knowledge schema-checks list` | Print every schema check attached in the namespace with its state, then the count of each state (knowledge.schema_checks.list). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--state` |
| `loom knowledge schema-checks run` | Run one target's schema check against its source, or with --all every check the namespace lists, one at a time (knowledge.schema_checks.run). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `<target_key>`, `--kind`, `--agent`, `--all` |
| `loom knowledge schema-checks show` | Print one target's schema check: its state, who declared it and when, the declared columns and a page of its results, newest first, each with its id and findings (knowledge.schema_checks.get). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `<target_key>`, `--kind`, `--agent`, `--before`, `--limit`, `--json` |
| `loom knowledge schema-checks set` | Attach a schema check to a shared memory or a document, or replace the one attached (knowledge.schema_checks.set, namespace admin). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `<target_key>`, `--kind`, `--agent`, `--from`, `--apply`, `--dry-run` |
| `loom knowledge schema-checks detach` | Detach the schema check of one target (knowledge.schema_checks.set with no objects, namespace admin). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `<target_key>`, `--kind`, `--agent`, `--apply`, `--dry-run` |
| `loom knowledge query-history` | A namespace's ClickHouse sources for schema checks and definition drafts, over a running server. |  |
| `loom knowledge query-history add` | Register a read-only ClickHouse source in the namespace; the server probes it with the account and stores nothing when the probe fails (knowledge.query_history.add, namespace admin). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `<name>`, `--host`, `--port`, `--insecure`, `--user`, `--database`, `--cluster`, `--no-query-log`, `--password-env` |
| `loom knowledge query-history list` | List the namespace's registered ClickHouse sources, one line each: name, host and port, databases, and whether the query log is read (knowledge.query_history.list, namespace admin). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `--json` |
| `loom knowledge query-history remove` | Remove a source's registration and clear its stored password (knowledge.query_history.remove, namespace admin). | `--namespace`, `--org`, `--server`, `--token`, `--profile`, `<name>`, `--apply`, `--dry-run` |
| `loom knowledge migrate-originals` | Move the document originals still held in ClickHouse, that a document, upload or ingestion needs, to LOOM_DOCUMENT_S3_BUCKET: each is copied to its own object, hash-verified and switched, fenced by… | `--org`, `--namespace`, `--dry-run` |
| `loom export` | Write a namespace's memories, or every namespace's, to a folder as Markdown files, one per memory, ready to commit to git. | `--server`, `--token`, `--profile`, `--org`, `--namespace`, `--out`, `--title`, `--include-tombstoned`, `--limit`, `--dry-run`, `--no-evidence`, `--own`, `--no-links`, `--include-high` |
| `loom import` | Write the memories in a folder from `loom export` into a namespace, or each namespace's folder into its namespace. | `<path>`, `--server`, `--token`, `--profile`, `--org`, `--namespace`, `--agent`, `--user-id`, `--session-id`, `--keep-sessions`, `--verify`, `--dry-run`, `--no-evidence`, `--no-lint`, `--force-import`, `--no-links`, `--prune` |
| `loom lint` | Check a folder `loom export` wrote, offline: the gate a memory repository's CI runs. | `<path>`, `--json`, `--strict` |
| `loom up` | Boot the local stack (Loom, its document extractor and ClickHouse) and print how to connect: creates .env and the ClickHouse config from their templates, runs docker compose up --build, waits for… | `--root`, `--file`, `--env-file`, `--no-build`, `--rebuild`, `--port`, `--timeout`, `--subject`, `--org`, `--namespace`, `--open` |
| `loom down` | Stop the local stack while preserving data; --delete-data performs a confirmed reset. | `--root`, `--file`, `--env-file`, `--delete-data`, `--yes` |
| `loom ch-setup` | Prepare a self-managed ClickHouse or a ClickHouse Cloud service for Loom: create the loom database and the read-only reader user, or print the SQL for an admin. | `--print-sql`, `--print-analyst-sql`, `--apply-analyst-sql` |
| `loom participant` | The Loom processes a provider change waits for. |  |
| `loom participant retire` | Verify exact physical death on this trusted host and retire its participant after all queries settle (the id is participant_id in /v1/health). | `--participant` |
| `loom deployment` | The configuration every replica checks itself against, and moving the deployment onto other stores. |  |
| `loom deployment publish` | Publish this env's configuration as the deployment's, replacing its root secret or LOOM_EMBEDDING_MODEL/DIM on purpose. | `--yes`, `--check` |
| `loom deployment status` | The deployment's shape, stores, memory authority, moves and absorbs, and the moves open to it with their commands. | `--json`, `--moves` |
| `loom deployment move` | Move this deployment onto another ClickHouse, add Postgres, or both, every row with it: Loom Lite to a ClickHouse server, a server to ClickHouse Cloud, ClickHouse to ClickHouse and Postgres. | `--to-clickhouse`, `--to-postgres`, `--parallel`, `--verify`, `--allow-live`, `--forget-deleted-orgs`, `--release-source`, `--abandon`, `--apply` |
| `loom settings` | Every setting's value in force, and overrides of the live ones. |  |
| `loom settings list` | Each setting: value, where it came from, whether live. | `--prefix`, `--changed`, `--json` |
| `loom settings set` | Override a live setting for the whole deployment; outlives a restart. | `<name>`, `<value>`, `--expect` |
| `loom settings reset` | Remove the override: back to the env or the default. | `<name>`, `--expect` |
| `loom settings history` | Recorded changes, newest first: who, the value before and after. | `<name>`, `--limit`, `--json` |
| `loom secrets` | Credentials, signing keys and the audit key stored sealed in the deployment's stores. |  |
| `loom secrets reseal` | Seal again under the sealing root what LOOM_SEALING_SECRET_PREVIOUS opens. | `--to-sealing-root`, `--dry-run`, `--check`, `--check-open` |
| `loom secrets rotate` | Make a new audit key. | `--audit-key` |
| `loom signing-key` | The token signing keys beside LOOM_JWT_SECRET, kept in ClickHouse (in Postgres under the Postgres authority). |  |
| `loom signing-key rotate` | Add a key; it signs once every process has loaded it. | `--algorithm`, `--activate-in` |
| `loom signing-key retire` | Stop a key (or 'default') verifying tokens. | `<kid>` |
| `loom signing-key record-root` | Record this LOOM_JWT_SECRET as the deployment's root secret, after replacing it on purpose (keys sealed under the old one stay unusable). |  |
| `loom signing-key list` | List the keys. |  |
| `loom provider-lock` | The provider configuration lock. |  |
| `loom provider-lock clear` | Free the provider configuration lock of a holder whose process stopped (refused while it renews, heartbeats or has a query running). | `--holder` |
| `loom deliveries` | Memory and mirror deliveries in Postgres mode. |  |
| `loom deliveries release` | Make parked deliveries due again with their attempts at 0, once what refused them is fixed. | `--org`, `--namespace`, `--apply`, `--dry-run` |
| `loom export-analytics` | Write one UTC day of usage and a namespace snapshot to S3 as Parquet, names hashed under LOOM_ANALYTICS_EXPORT_NAME_KEY. | `--bucket`, `--prefix`, `--day`, `--role-arn`, `--region`, `--expected-bucket-owner` |
| `loom sql-access` | Make, rescope or drop a ClickHouse user that reads a tenant's memory, conversations, request ledger and runs through the sql_v1_* views. |  |
| `loom sql-access grant` | Make the user read exactly this scope through the views named, creating it (and printing its password once) when there is none. | `--user`, `--org`, `--namespaces`, `--all`, `--views`, `--rotate` |
| `loom sql-access revoke` | Take the user's scope away, then drop the user. | `--user` |
| `loom sql-access list` | Every granted scope row, by SQL user, with its views. |  |
| `loom instance` | Move orgs between deployments: export a bundle on the source, import it on the target by a reviewed plan. |  |
| `loom instance export` | Write the selected orgs' namespaces, accounts, grants, memories and documents into a new bundle directory. | `--org`, `--namespace`, `--out` |
| `loom instance import` | Plan a bundle's import against this deployment and print it; with --apply and the plan's digest, write it. | `--bundle`, `--map`, `--expect-plan`, `--apply`, `--dry-run` |
| `loom instance merge` | Bring another installation's orgs here in one command: fetch its bundle, plan the import, and with --apply and the plan's digest write it. | `--from-lite`, `--from-env`, `--from`, `--from-bundle`, `--from-token-file`, `--org`, `--namespace`, `--map`, `--work`, `--expect-plan`, `--apply`, `--dry-run` |
| `loom instance absorb` | Bring every row of another deployment's orgs here, history included: copy while it serves (--live), then a last pass with it stopped lands its accounts and fences it. | `--from-clickhouse`, `--from-postgres`, `--org`, `--source-secret-file`, `--live`, `--abandon`, `--apply`, `--dry-run` |
| `loom workers` | The background workers of a running server. |  |
| `loom workers status` | Print each worker's state, its last pass and what the pass counted, and under the retirement of source copies its reading over 28 days (GET /v1/admin/workers.status; platform administrator). | `--worker`, `--failing`, `--json`, `--server`, `--token`, `--profile` |
| `loom org` | An org's deletion on this cell or deployment. |  |
| `loom org erase` | Run a deleted org's deletion again at the next org_delete pass: it erases and counts the org's rows again, then posts the deletion again. | `--org` |
| `loom reembed` | Re-embed vectors whose embedding_model != the configured embedder (run after changing LOOM_EMBEDDING_MODEL — Loom does not auto-re-embed). | `--org`, `--namespace`, `--batch-size`, `--in-database`, `--dry-run`, `--delete-old`, `--key-only`, `--resume` |
| `loom reextract` | Replay a namespace's raw evidence (memory.set_from_messages turns) through a running server's write path into ANOTHER namespace — the current extractor over the stored transcripts; the source is… | `--org`, `--namespace`, `--into`, `--base-url`, `--token`, `--dates`, `--concurrency`, `--limit-sessions`, `--dry-run` |
| `loom deploy-delta` | What a colour swap changed: the deployment's ledger rows (volume, errors, p50/p95, upstream spend per operation) and its ClickHouse statement shapes (runs, bytes, seconds) for a window on each side… | `--swap-at`, `--window-min`, `--ch-os-user`, `--cluster`, `--top`, `--json` |
| `loom entity-export` | Export a namespace's entity graph (co-occurrence edges + triples) to GraphML or JSON-LD for an external graph or RDF tool: one node per entity of the namespace's identity, with its other names as… | `--org`, `--namespace`, `--format`, `--output`, `--all`, `--no-identity` |
| `loom audit-namespace` | How a namespace is being used (namespace.audit): exact-key reads vs searches, hash keys, double-encoded and oversized values, hand-rolled index rows, leases stored as memories, version churn. | `--org`, `--namespace`, `--window-days`, `--samples`, `--json` |
| `loom mentor` | The store's advice to one agent (mentor.brief): what it called, the planes its namespace offers, the hints with their evidence, and how often past hints were followed. | `--org`, `--namespace`, `--agent`, `--window-days`, `--json` |
| `loom serve` | Boot the control plane (uvicorn). | `--host`, `--port`, `--log-level`, `--reload` |
| `loom lite` | Run Loom Lite: the server on embedded chDB, for one user on this machine. | `--port`, `--path`, `--open`, `--ephemeral`, `--ready-file`, `--stop-on-stdin-close`, `--restore-cleanup`, `--move`, `--to-clickhouse`, `--to-postgres`, `--forget-deleted-orgs`, `--release-source`, `--abandon`, `--apply`, `--export`, `--out`, `--org`, `--namespace`, `--local-llm` |
| `loom lite service` | Run Lite at login for this user on Windows, macOS or Linux. |  |
| `loom lite service install` | Install and start the user service. | `--port`, `--path` |
| `loom lite service status` | Show the service, its data directory and server health. |  |
| `loom lite service start` | Start the installed service. |  |
| `loom lite service stop` | Stop the service until the next login or start. |  |
| `loom lite service restart` | Restart the service to read loom.env again. |  |
| `loom lite service uninstall` | Stop and remove the service, keeping the data. |  |
| `loom lite service logs` | Show recent service logs. | `--follow` |
| `loom migrate` | Apply schema migrations against the configured CH. | `--status`, `--dry-run`, `--strict`, `--target`, `--migrations-dir`, `--discard-failed-model-change` |
| `loom reconcile-status` | Re-emit memory_embeddings rows whose status diverged from loom.memory (superseded / conflicted / duplicate marks the pool never saw), compared and re-emitted per identity row (org, namespace, agent… | `--org`, `--namespace`, `--all-namespaces`, `--since-days`, `--exclude`, `--limit`, `--apply`, `--dry-run` |
| `loom period-digest` | Write period digests — one derived semantic memory over K consecutive session digests of each identity in one namespace. | `--org`, `--namespace`, `--sessions`, `--max-identities`, `--max-periods`, `--apply`, `--dry-run`, `--rewrite` |
| `loom demote-activity-narration` | Find a namespace's extracted facts that narrate tool activity ('User read lines 1-1000 of X', 'Claude ran a command on …') with no durable outcome and demote (confidence x0.25) or label them through… | `--org`, `--namespace`, `--action`, `--classifier`, `--days`, `--limit`, `--apply`, `--dry-run` |
| `loom recalibrate` | Re-probe the embedder + run per-NS calibration immediately (otherwise this runs weekly via the recalibration worker). |  |
| `loom import-clickgap` | Import a ClickGap (Detector→Validator→Reviewer) SQLite export into Loom (lessons + typed entities + categories). | `--sqlite`, `--org`, `--namespace`, `--agent`, `--dry-run`, `--batch-size`, `--seed-recall-events` |
| `loom import-recall` | Import an external vector-recall agent-memory SQLite export into Loom. | `--sqlite`, `--org`, `--namespace`, `--agent`, `--base-url`, `--token`, `--dry-run` |
| `loom import-brain` | Import a markdown agent 'brain' directory into Loom: MEMORY.md (always-injected HOT layer) → profile.set sections; memory/contexts/*.md (read-on-demand WARM layer) → knowledge.add docs. | `--dir`, `--org`, `--namespace`, `--agent`, `--base-url`, `--token`, `--dry-run` |
| `loom import-native-memory` | Import Claude Code auto memory notes or Codex memories into Loom: listed unless --apply; a re-import writes what changed; --undo removes one import. | `--client`, `--project`, `--include-personal`, `--include-off-record`, `--include-deleted`, `--undo`, `--org`, `--namespace`, `--agent`, `--server`, `--token`, `--profile`, `--apply`, `--dry-run` |
| `loom claim-release` | Release a self-signup claim: revoke its grants, clear the owner, deactivate it. | `--org`, `--namespace`, `--yes` |
| `loom mint-token` | Mint a JWT locally (requires LOOM_JWT_SECRET and verified stores). | `--subject`, `--org`, `--namespaces`, `--roles`, `--platform-admin`, `--namespace-role`, `--saves-to`, `--ttl-days`, `--save`, `--read-scope`, `--read-user-id`, `--traffic-class`, `--consumer`, `--service-account`, `--user-token`, `--json` |
| `loom revoke-token` | Revoke one token by jti or subject (writes loom.revoked_tokens through the revocation module; needs the configured ClickHouse, or Postgres under the Postgres authority). | `--jti`, `--subject`, `--list`, `--org`, `--issued-before`, `--scim`, `--reason`, `--expires-at`, `--json` |
| `loom sso` | Carry password accounts over to single sign-on. |  |
| `loom sso adopt` | Let SSO sign-ins reach the password accounts whose email is at --domain: each person then signs in with the identity provider to their own account, its namespaces and data. | `--domain`, `--org`, `--skip`, `--keep-tokens`, `--apply`, `--dry-run` |
| `loom sso link` | Let one person's SSO sign-ins reach their password account registered under another address (a personal one, a +tag). | `--email`, `--org`, `--namespace`, `--apply`, `--dry-run` |
| `loom sso unlink` | Undo the links of one email: its grants stop admitting the accounts. | `--email`, `--apply`, `--dry-run` |
| `loom sso password-link` | Print a one-time link (valid for LOOM_PASSWORD_LINK_TTL_SECONDS, a day by default) that sets the password of an email's SSO accounts, for after single sign-on is turned off. | `--email`, `--org` |
| `loom bot` | Bots and CI jobs that sign in with a key or their CI's identity. |  |
| `loom bot create` | Register a bot: its namespaces, and a key (--generate-key or --public-key) and/or a CI trust (--issuer, --audience, --claim). | `--name`, `--org`, `--namespace-role`, `--generate-key`, `--public-key`, `--issuer`, `--audience`, `--claim`, `--jwks-uri`, `--max-token-age`, `--max-access-token-ttl`, `--max-agents`, `--agent-claim`, `--platform-admin`, `--read-only`, `--grants-only`, `--acting-for`, `--require-audience`, `--delegation`, `--redirect-uri`, `--reads-as`, `--audience-groups`, `--dry-run`, `--companion-writer`, `--declares-derivation`, `--isolates-contexts`, `--replace`, `--clear-flags` |
| `loom bot list` | Every bot, active or disabled. |  |
| `loom bot disable` | Refuse its proofs, and revoke the tokens it holds and the consents people gave it. | `--name` |
| `loom contracts` | Hold a census of bots' operations against the stable contracts. |  |
| `loom contracts check` | Check a census file against this build's operations, with no connection. | `--census` |
| `loom contracts report` | List each op every census bot called in its org, from the ledger, with its maturity, disposition and verdict. | `--census`, `--days`, `--principal`, `--json` |
| `loom identity` | The router's email-to-org index for this cell. |  |
| `loom identity reindex` | Write every account's and email grant's row of the router's email-to-org index for this cell's orgs, and delete the rows nothing names any more. | `--org` |
| `loom doctor` | Diagnose pre-boot misconfig (Python version, settings, JWT, CH reachability) and print the problem list /v1/health carries, each with its fix. | `--json`, `--client`, `--server-url`, `--pg-allow-role`, `--stray-orgs`, `--stray-orgs-budget`, `--capacity`, `--rollback-to`, `--quiet-s`, `--writers-window-s`, `--capacity-org`, `--capacity-namespace`, `--token`, `--security`, `--last`, `--remove`, `--yes` |
| `loom report` | Print the bug form's Environment field: versions and the `loom doctor` checks (a report on a memory or a document is filed and read with `loom reports`). | `--open` |
| `loom drops` | Print the memory ingest drop ledger (loom.memory_drops) for a namespace, by stage/reason — what the pipeline discarded, truncated or gave up on. | `--namespace`, `--org`, `--hours` |
| `loom namespaces-gc` | List (default) or erase throwaway namespaces — finished bench runs under the bench prefixes that nobody registered and nobody has written to for --idle-hours — in one list-scoped erasure saga per… | `--org`, `--prefix`, `--namespace`, `--exclude-prefix`, `--idle-hours`, `--include-registered`, `--erase`, `--skip-external`, `--batch`, `--show`, `--requester`, `--worker-pass` |
| `loom erasure-re-verify` | Re-verify failed erasure sagas: print each one's last step-named reason and a fresh residue census (default, read-only); --resume re-runs them from their checkpoint past the recovery worker's… | `--org`, `--id`, `--resume`, `--skip-external`, `--completed-since`, `--purge`, `--orphan-graph`, `--erase`, `--batch`, `--show`, `--requester` |
| `loom reconcile` | After a restore, make again in the restored store the restrictive changes the governance journal holds past each table group's point, listing those it cannot, and the erasures and redactions the… | `--restored`, `--point`, `--report`, `--journal-read-only`, `--allow-live`, `--json`, `--apply`, `--dry-run` |
| `loom restore-cleanup` | After a restore of a ClickHouse-only deployment or a Loom Lite directory, end the connected-account and crawl-source authority the restored copy brought back. | `--apply`, `--dry-run` |
| `loom governance-journal` | Read the governance journal: the signed, append-only record of every governance change, on the document bucket or in Postgres. |  |
| `loom governance-journal export` | Verify the journal from record 1, then write each record's signed note to `DIR/seq/<n>` and each audit key of its key history to `DIR/keys/<kid>.vkey`, for an offline check with a standard… | `--out` |
| `loom backup` | Take native ClickHouse backups of Loom's table groups to backup_destination, record each one in loom.backup_points, and restore them into a fresh database. |  |
| `loom backup prepare` | Check backup_destination, fold the lightweight-update patch parts of each group's tables and probe that none is left unfolded, then print the backup schedule. | `--group` |
| `loom backup run` | Back up each named group, in the order given: fold and probe its patch parts, take a BACKUP incremental on its last full one (a full every 7 days, or with --full) and record its point. | `--group`, `--full`, `--json` |
| `loom backup restore` | With every server and worker stopped, restore one path per group, all of one migration head, into a fresh database of the source's name: migrate it to that head, restore the groups' tables, print the… | `--from`, `--apply`, `--dry-run` |
| `loom restore-drill` | Time a restore of production's native backups on a drill deployment against the recovery time of its capacity class, and record the result on production. |  |
| `loom restore-drill run` | On a drill deployment (its own empty ClickHouse and Keeper paths, LOOM_CH_DATABASE equal to production's, every worker off): restore every group, reconcile with the governance journal read only… | `--capacity-class`, `--from`, `--report` |
| `loom restore-drill record` | On production: record a drill report as the deployment's newest restore drill in loom.backup_points, which loom doctor and LoomRestoreDrillFailed read. | `--report` |
| `loom upgrade` | Check an upgrade of a self-hosted ClickHouse: record a staging soak, refuse the upgrade without a recent backup and that soak, and keep the compatibility window. |  |
| `loom upgrade soak-record` | On staging, hourly: append each replica's release and uptime to the soak record FILE (owner-only, replicas named by a hash), then print the span the release every replica runs has soaked. | `--record` |
| `loom upgrade check` | On production, before upgrading ClickHouse: refuse a target below Loom's floor or below a running replica, without a restorable backup of every group from the last 24 hours, or without a staging soak… | `--target`, `--soak-record`, `--soak-days` |
| `loom upgrade window` | During and after a roll: check that every replica pins compatibility to the oldest running line while releases are mixed, and say until when to keep the pin (24 hours after the last replica started)… | `--from` |
| `loom authority` | The deployment's memory authority. |  |
| `loom authority switch` | Switch a stopped deployment's memory authority from ClickHouse to the Postgres LOOM_PG_DSN names, copying what Postgres holds; run with LOOM_STORAGE_AUTHORITY=clickhouse. | `--threads`, `--apply`, `--abort`, `--forget-deleted-orgs` |
| `loom authority migrate` | Move the memory authority from ClickHouse to Postgres. | `--precopy`, `--abort`, `--status`, `--threads`, `--fingerprint-timeout`, `--loom-user`, `--next-user`, `--pg-capacity-gb` |
| `loom org-usage` | Each org's usage counters under Postgres. |  |
| `loom org-usage recount` | Count one org's live memories and sources with no time bound and correct its usage counters; the org's limit is checked from then on. | `--org` |
| `loom router` | The router in front of a deployment's cells. |  |
| `loom router serve` | Serve the placement, lookup and operator APIs; route other requests to cells. | `--host`, `--port`, `--log-level` |
| `loom router migrate` | Apply the directory's pending migrations. |  |
| `loom router identity` | The email-to-org index's lookup keys. |  |
| `loom router identity check-key` | Check that no row of the email-to-org index is held under a lookup key, so it can be removed from LOOM_ROUTER_IDENTITY_LOOKUP_KEYS; fails while rows remain (run `loom identity reindex` on every cell… | `<key_id>` |
| `loom cell` | Operate a deployment's cells through the router's directory. |  |
| `loom cell scim-token` | Generate a cell's SCIM token offline. |  |
| `loom cell scim-token new` | Print a random token for the named cell. | `--cell` |
| `loom cell each` | Run a supported admin command in every cell. | `--router`, `--credentials`, `--state`, `--resume`, `<command>` |
| `loom cell automation` | Prove and register distinct automation and recovery bot keys. | `--cell`, `--router`, `--automation-bot`, `--automation-thumbprint`, `--automation-key`, `--recovery-bot`, `--recovery-thumbprint`, `--recovery-key`, `--ca-file` |
| `loom cell credential` | Make a router credential, or rotate a cell's. | `<action>`, `--cell`, `--next`, `--finish`, `--revert`, `--operator`, `--router` |
| `loom cell limit` | Close, reopen or bound a cell to new orgs. | `--cell`, `--closed`, `--open`, `--placements-max`, `--router` |
| `loom cell which` | Print the lookup's cell and host for an org (the first cell if not placed). | `--org`, `--router` |
| `loom cell remove` | Remove the directory row of a cell attaching with no placement. | `--cell`, `--router` |
| `loom cell place` | Place an org in this cell and record its tenancy. | `--cell`, `--org`, `--router` |
| `loom cell prepare` | Register this cell in the router's directory and write its rows. | `--cell`, `--host`, `--credential-sha256`, `--probe-url`, `--upstream-url`, `--wait`, `--router` |
| `loom cell attach` | Attach a prepared cell: place its orgs, serve. | `--cell`, `--wait`, `--scan-budget`, `--dry-run`, `--ch-allow-user`, `--ch-allow-user-directory`, `--ch-allow-object`, `--ch-allow-replica`, `--pg-allow-role`, `--revoke-unprovisioned`, `--router` |
| `loom cell restore` | Repair a stopped cell's metadata before reconciliation. | `--cell`, `--router`, `--wait` |
| `loom cell update` | Reserve configuration, finish or revert its rollout, or refresh verified addresses. | `--cell`, `--config`, `--finish`, `--revert`, `--probe-url`, `--revoke-unprovisioned`, `--router`, `--wait` |
| `loom tracker-probe` | Read-only first contact with the tracker source: counts and newest timestamps per upstream table per credential, breaker states, each org's configured tracker namespaces. |  |
| `loom tracker-contract-check` | Read-only: does each tracker source's schema meet the record contract (docs/features/tracker/record-contract.md)? | `--source`, `--namespace`, `--org`, `--json` |
| `loom tracker-dupcheck-fit` | Refit tracker.duplicate_check's calibrated confidence for one tracker namespace now: replays the duplicate gold at filing time, fits, stores the fit. | `--namespace`, `--org`, `--negatives`, `--dry-run`, `--out` |
| `loom tracker-embed-reset` | Clear the tracker_embed pass cursors of one tracker namespace so the next pass re-walks the window and re-embeds every item whose text recipe changed. | `--namespace`, `--org`, `--kind`, `--apply`, `--dry-run` |
| `loom tracker-feed` | Maintain a team's GitHub or Linear tracker record |  |
| `loom tracker-feed init` | Initialize the team's tracker record database | `--org`, `--writer-user`, `--writer-password-env`, `--host`, `--port`, `--database`, `--insecure` |
| `loom tracker-feed configure` | Enable one allowlisted repository for a source, with a sealed provider token or an application key | `--org`, `--writer-user`, `--writer-password-env`, `--source`, `--repo`, `--app-id`, `--installation-id`, `--app-key-file`, `--provider`, `--token-env`, `--read-only-token`, `--max-pages` |
| `loom tracker-feed sync` | Import issues, pull requests and comments from an allowlisted repository into the tracker record | `--org`, `--writer-user`, `--writer-password-env`, `--source`, `--repo`, `--app-id`, `--installation-id`, `--app-key-file` |
| `loom tracker-feed documents` | Show the issue documents of the feed; --rebuild composes them again from the stored rows. | `--org`, `--writer-user`, `--writer-password-env`, `--source`, `--repo`, `--rebuild` |
| `loom tracker-feed ignore` | Leave out of the feed's documents the issues with these labels, the issues and comments by the logins of --login, and the comments by the logins of --comment-login, keeping the issues those logins… | `--org`, `--writer-user`, `--writer-password-env`, `--source`, `--label`, `--login`, `--comment-login`, `--remove-label`, `--remove-login`, `--remove-comment-login` |
| `loom tracker-feed retention` | Follow, for one repository, the retention and first-run window of the knowledge table source that reads its documents: each sync of the repository then retires the issues and pull requests last… | `--org`, `--writer-user`, `--writer-password-env`, `--source`, `--repo`, `--follow`, `--clear` |
| `loom namespaces-adopt` | Give namespaces that hold live memory and no registry row an owner row: kind=bench under the bench prefixes, else memory; retention_days 0, no TTL. | `--org`, `--owner`, `--prefix`, `--namespace`, `--kind`, `--apply`, `--dry-run`, `--show` |
| `loom sensitivity-sweep` | Label live rows the sensitivity detector would have labelled on write but a path skipped. | `--org`, `--namespace`, `--since-days`, `--limit`, `--show`, `--only-shape`, `--apply`, `--dry-run` |
| `loom integrity-repair` | Read the row-level integrity gauges (dim-0 rows holding a vector, tombstoned_at/status drift, active rows past valid_to) and, with --apply, re-emit the dim-0 rows with their true dimension so search… | `--org`, `--namespace`, `--limit`, `--show`, `--apply`, `--dry-run` |
| `loom rechunk` | Cut a namespace's knowledge documents, or one source's, again from their stored text under the current window settings and embedder. | `--org`, `--namespace`, `--source`, `--source-uri`, `--json`, `--apply`, `--dry-run` |
| `loom export-actions` | Export the action schema derived from the operation registry — an MCP tools/list manifest with loom extras (json) or the Cedar schema (cedar) a policy gateway governs the surface with. | `--format`, `--output` |
| `loom lexical-stats-rebuild` | Recompute BM25 document frequency and the spelling counts for a namespace from its live rows (the views that fold them only see inserts; supersession and tombstones leave stale vocabulary behind), or… | `--org`, `--namespace`, `--no-knowledge`, `--no-memory`, `--no-sessions`, `--backfill` |
| `loom lexical-postings-status` | Print the state of the postings (each chunk's stored term counts) of every namespace of an org, the largest first: none, filling or complete, the chunks with postings, the last check and a reset… | `--org`, `--namespace` |
| `loom lexical-postings-reset` | Ask the postings worker to delete one namespace's postings and write them again from its chunks, after a suspected fault. | `--org`, `--namespace` |
| `loom version` | Print installed Loom version. |  |
| `loom install` | Wire Loom into a local AI client's config. | `--client`, `--hook`, `--remove`, `--server-url`, `--token`, `--name`, `--toolset`, `--dry-run`, `--force`, `--record-sessions` |
| `loom demo` | The first five minutes: ingest this repo's AGENTS.md (or --file) into the knowledge plane the way `make ingest` does, ask it a question, and print the answer with its evidence rows. | `--file`, `--question`, `--tags`, `--base-url`, `--token`, `--org`, `--namespace`, `--root`, `--search-only` |
| `loom evaluate` | Run a walkthrough against a Loom server and check each step's claim. |  |
| `loom evaluate memory` | Team memory: two agents share, change and protect one decision, in a throwaway namespace removed at the end. | `--server`, `--token`, `--profile`, `--org`, `--part-two`, `--keep`, `--json` |
| `loom init` | Create an identity on a Loom server. | `--agent`, `--server-url`, `--org`, `--purpose`, `--ttl-days`, `--token-path`, `--config-path`, `--no-files`, `--json` |
| `loom ingest-transcript` | Import into Loom's conversation record the sessions coding tools keep on this machine, a transcript file, or a Claude or ChatGPT export .zip. | `--server`, `--token`, `--profile`, `--org`, `--namespace`, `--agent`, `--thread-id`, `--file`, `--discover`, `--project`, `--client`, `--extract`, `--undo`, `--newest`, `--retention-days`, `--list`, `--title`, `--since`, `--until`, `--select`, `--apply`, `--dry-run` |
| `loom memory-search` | Print one line per memory.search hit, with filter flags; --json-agent emits a `{command, results}` JSON envelope for agent pipelines. | `--server`, `--token`, `--profile`, `--org`, `--namespace`, `--agent`, `--user-id`, `--query`, `--top-k`, `--search-mode`, `--namespace-scope`, `--reviewed-only`, `--since`, `--until`, `--entity-type`, `--tag`, `--type`, `--explain`, `--json`, `--json-agent` |
| `loom set-host` | Designate the Loom host(s) for this deployment. | `<emails>`, `--env-file`, `--append`, `--dry-run` |

<!-- prettier-ignore-end -->
<!-- END GENERATED: cli -->

## Related

- [Operations reference](./operations.md): the ops the client commands call.
- [Maintenance](../operations/maintenance.md): re-embed, backfills and repairs.
- [Code index operations](../operations/code-index-operations.md).
- [Upgrades](../operations/upgrades.md): `loom migrate` in the upgrade procedure.
- [Local development](../development/local-development.md).
