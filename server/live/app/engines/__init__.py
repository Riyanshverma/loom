"""The engines a registration may name, each one adapter: the one engine registry.

An adapter says what its engine accepts on an add (its credential modes, the fields it
needs and the ones it refuses, the defaults a field left unset takes, whether this
deployment can serve it at all), whether it seals a secret or an `obo` registration's
signing key, whose account a person's operation reads, how it keeps its own options,
which checklist proves a candidate, how it parses a spec, gives a stored one back to
parse again and proves its operations with their golden parameters, which runners run an
approved operation and an ad hoc statement, and the dialect the ad hoc guard reads a
statement in. The handlers name no engine: they read the adapter.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final

from server.live.api.models_sources import LiveSourceAddInput, PromqlOptions
from server.live.app import checklist
from server.live.app.checklist import Candidate
from server.live.app.engines import clickhouse, mapped, postgres, promql
from server.live.domain import promql as promql_text
from server.live.domain import spec
from server.live.domain.checks import CheckResult
from server.live.domain.model import Operation, Runner, Spec
from server.live.domain.spec import SpecRefusal
from server.live.domain.sqltext import Dialect

# (candidate, secret, *, principal) -> (results, the target's version, objects JSON)
Checklist = Callable[..., Awaitable[tuple[list[CheckResult], str, str]]]
# (raw, *, namespace, source_name, limits, now, cluster_reads, attest_read_posts) -> the
# spec or its refusals
SpecParser = Callable[..., Spec | list[SpecRefusal]]
# (row, spec, *, deadline, principal, approver) -> the golden check's result, which vets
# every host of the row first: an approval lists them all for the org's live calls.
# `approver` is the subject of the approving person's own sign-in session, '' for any
# other caller.
SpecCheck = Callable[..., Awaitable[CheckResult]]


def _no_options(_: LiveSourceAddInput) -> str:
    return "{}"


def _no_option_fields(_: str) -> Mapping[str, Any]:
    return {}


def _no_target(_: str) -> tuple[Any, ...]:
    return ()


def _canonical_input(s: Spec) -> tuple[Mapping[str, Any], tuple[str, ...]]:
    return spec.canonical(s), ()


def _spec_field(i: int, _: Operation, loc: Sequence[int | str]) -> str:
    return spec.field_path(("operations", i, *loc))


@dataclass(frozen=True, slots=True)
class EngineAdapter:
    engine: str
    # The credential modes it takes.
    modes: frozenset[str]
    # The add fields the engine needs, and those it refuses when sent.
    required: frozenset[str]
    refused: frozenset[str]
    needs_secret: Callable[[Candidate], bool]
    # Every check before the golden one.
    checklist: Checklist
    # The value an add field still unset after a re-add's merge takes (a first add that
    # left it out, or a sent null), before `required` is checked; never a refused field.
    defaults: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    # The engine's own options as stored (`engine_json`), and back: the add fields an
    # `engine_json` holds, which a re-add that leaves them out keeps.
    options: Callable[[LiveSourceAddInput], str] = _no_options
    option_fields_of: Callable[[str], Mapping[str, Any]] = _no_option_fields
    # An engine whose credential mode follows from its options; None: the input's.
    mode_of: Callable[[LiveSourceAddInput], str] | None = None
    # What of an `engine_json` decides where, and as whom, the stored secret goes or the
    # operations run, beside the host, port, TLS, login and replica hosts
    # (`checklist.target`): a re-add that changes it sends the credential again and drops
    # the golden check.
    target_of: Callable[[str], tuple[Any, ...]] = _no_target
    # Refuses, before the checklist runs and anything is stored, an add this deployment
    # cannot serve (`ValidationError`, reason `engine_unavailable`); None admits all.
    admits: Callable[[Candidate], None] | None = None
    # Whether an `obo` registration holds the key its runner signs a grant to the upstream
    # with for each call (`hop_grant`); the mapped engine's source worker reads as the
    # person itself.
    signs_hop_grants: bool = True
    # Whether a `connected` or `obo` operation reads each caller's own account
    # (`leg_identity.account_owner`) rather than the registration owner's.
    reads_callers_account: bool = False
    # How a spec of the engine is parsed, and its golden check; None: the engine serves
    # no spec. The parser never sees the document's entity catalogues, which the handlers
    # read around it for every engine (`spec.with_catalogues`).
    parse_spec: SpecParser | None = None
    check_spec: SpecCheck | None = None
    # The spec and attestations of the set that gives a stored spec again, which an
    # approval parses against the source as it is now.
    spec_input: Callable[[Spec], tuple[Mapping[str, Any], tuple[str, ...]]] = _canonical_input
    # The path of the key the set sent the field at a location of the stored definition
    # of a parsed spec's operation under, by the operation's index: what a refusal of its
    # card text names.
    op_field: Callable[[int, Operation, Sequence[int | str]], str] = _spec_field
    # Whether each operation names the credential mode it runs under
    # (`Operation.credential_mode`), so the registration's own decides none of its calls.
    op_modes: bool = False
    # What runs one approved operation of a leg; None: the engine runs none.
    runner: Runner | None = None
    # What runs one ad hoc statement or query that a reader wrote, and the call field
    # that carries its text; `adhoc_runner` None: the engine runs none.
    adhoc_runner: Runner | None = None
    adhoc_field: str = "sql"
    # How the ad hoc guard reads a statement's text (`sqltext`).
    dialect: Dialect = "clickhouse"
    # Whether the database is where the login connects, so a re-add that changes it moves
    # the source, as another host does: its approval waits for the golden check there.
    # Postgres's decides which tables a connection sees; ClickHouse's only names the
    # default for an unqualified table.
    database_moves: bool = False


def _always(_: Candidate) -> bool:
    return True


def _never(_: Candidate) -> bool:
    return False


# A mapped registration's own add fields, which every other engine refuses.
_MAPPED_FIELDS: Final = frozenset(
    {"worker_id", "profile_digest", "account_profile_digest", "placement_values"}
)


def _promql_options(i: LiveSourceAddInput) -> str:
    return (i.promql or PromqlOptions()).model_dump_json()


def _promql_fields(engine_json: str) -> Mapping[str, Any]:
    """The stored options as the `promql` add field: the validated model, which an admin's
    view and a re-add's merge take without validating it again."""
    return {"promql": promql.options_of(engine_json)}


def _promql_mode(i: LiveSourceAddInput) -> str:
    return "none" if (i.promql or PromqlOptions()).auth == "none" else "service"


def _promql_target(engine_json: str) -> tuple[Any, ...]:
    """The path, the auth and the tenant a credential is sent to: another tenant behind
    the same host is another target."""
    o = promql.options_of(engine_json)
    return (o.path_prefix, o.auth, o.tenant_header, o.tenant_value)


ENGINES: dict[str, EngineAdapter] = {
    "clickhouse": EngineAdapter(
        "clickhouse",
        modes=frozenset({"service"}),
        required=frozenset({"host", "login", "objects"}),
        refused=frozenset({"promql", *_MAPPED_FIELDS}),
        needs_secret=_always,
        checklist=checklist.run_full,
        defaults=MappingProxyType({"port": 8443, "database": "default"}),
        parse_spec=spec.parse_spec,
        check_spec=checklist.check_spec,
        runner=clickhouse.run_operation,
        adhoc_runner=clickhouse.run_sql_leg,
    ),
    # A Prometheus-compatible query API: its mode follows its auth, and it reads no
    # tables, so every table field, the cluster switch, a database and replica hosts are
    # refused.
    "promql": EngineAdapter(
        "promql",
        modes=frozenset({"service", "none"}),
        required=frozenset({"host", "promql"}),
        refused=frozenset(
            {
                "objects",
                "attested_objects",
                "required_filters",
                "value_columns",
                "cluster_reads",
                "database",
                "replica_hosts",
                *_MAPPED_FIELDS,
            }
        ),
        needs_secret=promql.needs_secret,
        checklist=promql.check,
        defaults=MappingProxyType({"port": 443}),
        options=_promql_options,
        option_fields_of=_promql_fields,
        mode_of=_promql_mode,
        target_of=_promql_target,
        parse_spec=promql_text.parse_spec,
        check_spec=promql.check_spec,
        runner=promql.run,
        adhoc_runner=promql.run,
        adhoc_field="promql",
    ),
    "postgres": EngineAdapter(
        "postgres",
        modes=frozenset({"service"}),
        required=frozenset({"host", "database", "login", "objects"}),
        # ClickHouse's estimate, value index and cancel facts, which no Postgres path reads,
        # and a metrics API's options.
        refused=frozenset(
            {
                "cluster_reads",
                "required_filters",
                "value_columns",
                "attested_objects",
                "replica_hosts",
                "promql",
                *_MAPPED_FIELDS,
            }
        ),
        needs_secret=_always,
        checklist=postgres.check,
        defaults=MappingProxyType({"port": 5432}),
        parse_spec=postgres.parse_spec,
        check_spec=postgres.check_spec,
        runner=postgres.run,
        adhoc_runner=postgres.run,
        dialect="postgres",
        database_moves=True,
    ),
    # The source worker holds every upstream credential and reaches the upstream: the
    # registration names no host and seals no secret or key, refuses a database's and a
    # metrics API's fields, and runs no ad hoc statement.
    "mapped": EngineAdapter(
        "mapped",
        modes=frozenset({"service", "connected", "obo", "none"}),
        required=frozenset({"worker_id", "profile_digest"}),
        refused=frozenset(
            {
                "host",
                "port",
                "secure",
                "database",
                "login",
                "credential",
                "objects",
                "replica_hosts",
                "cluster_reads",
                "attested_objects",
                "value_columns",
                "required_filters",
                "ad_hoc_sql",
                "promql",
            }
        ),
        needs_secret=_never,
        checklist=mapped.check,
        options=mapped.options_of,
        option_fields_of=mapped.option_fields_of,
        target_of=mapped.target_of,
        admits=mapped.admits,
        signs_hop_grants=False,
        reads_callers_account=True,
        parse_spec=mapped.parse_spec,
        check_spec=mapped.check_spec,
        spec_input=mapped.spec_input,
        op_field=mapped.op_field,
        op_modes=True,
        runner=mapped.run,
    ),
}


def adapter(engine: str) -> EngineAdapter | None:
    return ENGINES.get(engine)


def op_mode_engines() -> list[str]:
    """The engines whose operations each name the mode they run under (`op_modes`)."""
    return sorted(e for e, a in ENGINES.items() if a.op_modes)


def holds_signing_key(engine: str, credential_mode: str) -> bool:
    """Whether a registration of `engine` under `credential_mode` holds the key its grants
    to the upstream are signed with: an `obo` one, unless its engine signs none."""
    a = adapter(engine)
    return credential_mode == "obo" and (a is None or a.signs_hop_grants)


def reads_callers_account(engine: str) -> bool:
    """Whether a person's operation of `engine` reads each caller's own account
    (`reads_callers_account`); False for an engine this build does not serve."""
    a = adapter(engine)
    return a is not None and a.reads_callers_account


def runs_sql(engine: str) -> bool:
    """Whether a source of `engine` whose ad hoc switch is on runs SQL a reader wrote:
    False for an engine that runs other text or none, or one this build does not serve."""
    a = adapter(engine)
    return a is not None and a.adhoc_runner is not None and a.adhoc_field == "sql"


def dialect_of(engine: str) -> Dialect:
    """The dialect `engine`'s statements are read in: ClickHouse's for an engine this build
    does not serve, whose text is read only for a refusal's suggestions."""
    a = adapter(engine)
    return a.dialect if a is not None else "clickhouse"
