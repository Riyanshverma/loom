"""Code inside `except ... as e` never formats `e` outside a logging call, unless a
file's baseline says so: an exception's text can carry a statement, the server's
address or another row's values, and text kept in a raise, a return, a response
field, a stored column or an outcome reaches a caller. Use `caller_text(e)` and log
the text. Each site the baseline counts was checked by hand: it quotes the caller's
own input (a pattern, a token, a document) or Loom-written text, or its text stays
internal (a string check, a list only logged, a column no op returns, the operator's
output). Raise a count only for such a site, and write its reason beside the entry.
A logging call's arguments are not counted, nor is `server/cli`, which prints to the
operator who ran it. The scan reads the handler's own body: a helper or a new
exception that is passed the caught one (`raise Refused(e)`, whose text is then `e`'s)
and formats it, an exception taken from
`asyncio.gather(..., return_exceptions=True)`, `task.exception()` or an `__exit__`, an
attribute kept unformatted (`error=e.stderr`), an alias formatted after the handler
ends or bound inside a logging call, `traceback` or `sys` imported under another
name, a serialiser that stringifies it (`json.dumps(..., default=str)`,
`Template.substitute`), and a reviewed site swapped for a new one in the same file
are not caught, so review those by hand. CH-free."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

from scripts.gates import ratchet

ROOT = Path(__file__).resolve().parents[2]
_LOGGING = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical"})
# The names a module's logger goes by (`log = logging.getLogger(...)`), and the module.
_LOGGERS = frozenset({"log", "logger", "_log", "logging"})

# {path: places inside `except ... as e` that format `e` outside a logging call}.
BASELINE = {
    # the model provider's HTTP status code, an integer: none of the response's text
    "server/assistant/app/runtime.py": 1,
    # read_link: open_artifact's refusal, which quotes only the link the caller sent, kept
    # in LinkExpired and LinkInvalid, whose text no caller answers (each answers its own).
    "server/auth/consent.py": 1,
    # verify_proof's ProofError: Loom-written, it names the check the caller's own proof
    # failed and quotes of the proof only its method.
    "server/auth/dpop.py": 1,
    # three of them in open_artifact: PyJWT's text of the link or code the caller sent, as
    # verify_token's quote the caller's own token.
    "server/auth/jwt.py": 9,
    "server/auth/login.py": 1,
    "server/auth/machines.py": 3,
    # the token endpoint's ProofError, as dpop.py's.
    "server/auth/oauth.py": 1,
    "server/auth/oidc.py": 1,
    "server/auth/routes.py": 2,
    "server/auth/scim_routes.py": 1,
    # PyJWT's text of the event token the caller posted, as jwt.py's.
    "server/auth/security_events.py": 1,
    "server/auth/self_signup.py": 1,
    "server/boot.py": 1,
    "server/clients/_http_errors.py": 1,
    "server/clients/github.py": 1,
    # _mint's failure names the token endpoint's HTTP status, an integer: none of the
    # answer's text.
    "server/clients/linear.py": 1,
    "server/code/app/blame.py": 1,
    # normalize_path's ValueError: Loom-written, it quotes none of the path it refuses.
    "server/code/app/draft_doc.py": 1,
    # normalize_path's ValueError: Loom-written, it quotes none of the path it refuses.
    "server/code/app/draft_targets.py": 1,
    "server/code/app/grep.py": 1,
    "server/code/app/index/compaction.py": 1,
    "server/code/app/index/compiler_tier.py": 1,
    "server/code/app/index/coverage_import.py": 1,
    "server/code/app/index/egress_relay.py": 1,
    "server/code/app/index/entry_lock.py": 1,
    "server/code/app/index/gitrepo.py": 1,
    "server/code/app/index/ingest.py": 1,
    "server/code/app/index/instructions_lint.py": 2,
    "server/code/app/index/ingest_pass.py": 7,
    "server/code/app/index/pass_commit.py": 2,
    # Six more sites record `gitrepo.failed_read(cfg, e)`: git's words for an operator's
    # entry and a network remote, the exit code alone for an entry added by path.
    "server/code/app/index/pass_fetch.py": 3,
    "server/code/app/index/pass_stream.py": 2,
    "server/code/app/index/risk_fit.py": 1,
    "server/code/app/index/sandbox.py": 1,
    "server/code/app/index/seatbelt_exec.py": 1,
    # the second git clean's failure keeps one path git printed, relative to the checkout
    "server/code/app/index/tier_checkout.py": 1,
    "server/code/app/memory_links.py": 1,
    "server/code/app/repo_admin.py": 7,
    # parse's AudienceGrantsError: Loom-written, it quotes only the caller's own grant.
    "server/code/app/repo_audience.py": 1,
    "server/code/app/search/handler.py": 1,
    # _compiled_globs' reason a glob of the operator's code_search_generated_globs is
    # refused: kept in a list that is only logged
    "server/code/app/search/priors.py": 1,
    "server/code/domain/index/instruction_sync.py": 2,
    # an operator entry's AudienceGrantsError: only its reason, a fixed word, is kept.
    "server/code/domain/index/repos.py": 1,
    "server/code/workers/backport_gaps.py": 2,
    "server/code/workers/coverage_import.py": 1,
    "server/code/workers/crossref.py": 1,
    "server/code/workers/embed_recovery.py": 1,
    "server/code/workers/graph_stats.py": 4,
    "server/code/workers/pr_history.py": 5,
    "server/code/workers/scip_apply.py": 1,
    "server/code/workers/summary.py": 3,
    "server/core/caller_regex.py": 1,
    "server/core/ch.py": 1,
    "server/core/deployment_config.py": 1,
    # plan: NotReplayable's Loom-written reason, which names a column type, field or table
    # and quotes no value.
    "server/core/governance_replay.py": 1,
    "server/core/runtime_files.py": 1,
    # The upgrade floor's refusal keeps KeeperRequired's text, which can hold the driver's
    # error: the run prints it for the operator, and no op answers it.
    "server/core/schema/migrate.py": 6,
    "server/core/schema/table_rebuild.py": 3,
    "server/embedding/_cache.py": 1,
    "server/erasure/api/erasure.py": 1,
    "server/erasure/app/backends.py": 1,
    "server/erasure/app/handlers.py": 1,
    "server/erasure/domain/scopes.py": 1,
    "server/erasure/workers/recovery.py": 1,
    "server/identity/app/claim_release.py": 1,
    # RefSyntax.reason: a Loom-written reason code that picks the message; the exception
    # holds none of the ref.
    "server/identity/app/code_refs.py": 1,
    "server/identity/app/collections.py": 1,
    # consent.WrongAccount: its one Loom-written sentence, naming no account.
    "server/identity/app/delegation.py": 1,
    "server/identity/app/history_policy.py": 1,
    "server/identity/app/history_policy_ops.py": 2,
    # absorb_source.BadAddress: Loom-written, it names the address shape it expects and
    # quotes none of the URL, which can carry a password.
    "server/identity/app/instance_transfers.py": 1,
    # A JSON document's syntax fault: json's fixed message and the line, neither of which
    # quotes the caller's document.
    "server/identity/app/ontology_plan_apply.py": 2,
    # ParseFailed.path, a file path in the repository the pass reads and none of the
    # parser's text: kept in the pass's errors, a list that is only logged.
    "server/identity/app/ontology_refs_follow.py": 1,
    # check_authorized's refusal: Loom-written, quoting the caller's own org and namespace.
    "server/identity/app/public_grant.py": 1,
    # AuthUnavailable's wait, an integer, and BotFlagsPending's Loom-written text, which
    # names the bot's flags this server does not enforce.
    "server/identity/app/scim_groups.py": 2,
    "server/insights/app/admin_routes.py": 2,
    # check_authorized's refusal: Loom-written, quoting the caller's own org and namespace.
    "server/insights/app/ops.py": 1,
    "server/insights/app/provider_validation.py": 3,
    "server/insights/store/deploy_delta.py": 1,
    # token_for's cleanup compares a failed refresh's text with GRANT_REFUSED, a string
    # check: the text goes nowhere.
    "server/knowledge/app/connected_accounts.py": 1,
    # A contract refusal's message (`contract_choice.ChoiceRefused`): Loom-written, quoting
    # the caller's own choice and what the source's contract allows.
    "server/knowledge/app/contract_admin.py": 1,
    "server/knowledge/app/conversations.py": 1,
    # gold_from_json's ValueError: Loom-written, it names the field of the caller's own
    # decision and what the field needs, and quotes none of an item's text.
    "server/knowledge/app/decision_labels.py": 1,
    "server/knowledge/app/document_checks.py": 2,
    # the download gate's refusals (effective_auth, personal_namespace, check_acted_for,
    # check_authorized): Loom-written text that quotes only what the caller sent (its
    # namespace, the subject it acts for), as the op endpoint answers them.
    "server/knowledge/app/download_routes.py": 2,
    "server/knowledge/app/extractors.py": 3,
    # A transcription option's path and rule (`MediaOptionsInvalid`), which quote no value.
    "server/knowledge/app/ingest.py": 1,
    # A transcriber's refusal of a code Loom names no text for, bounded by the client as
    # the document path's; a transcript check's path and rule, which quote no value.
    "server/knowledge/app/ingest_run.py": 6,
    "server/knowledge/app/originals.py": 7,
    "server/knowledge/app/query.py": 1,
    "server/knowledge/app/readable.py": 2,
    "server/knowledge/app/source_probes.py": 11,
    # DeliveryRefused, WebhookRefused and HintStoreUnavailable texts: Loom-written check
    # names, logged or kept in a refusal the route answers without its text, never a
    # header, the body or a secret.
    "server/knowledge/app/source_push.py": 3,
    # A rule's BAD_CONFIG, Loom-written and quoting the caller's own value, named by its index.
    "server/knowledge/app/source_set_rules.py": 1,
    "server/knowledge/app/source_sync.py": 5,
    # PermissionRefused.names, the installation's permissions beyond read, which the turn's
    # failure names: each a name of the client's checked shape (any other reads
    # `unrecognised_permission`) and a level of its checked shape (any other reads
    # `unrecognised_level`), the whole cut to 200 characters, and none of the answer's
    # other text.
    "server/knowledge/app/source_sync_github.py": 1,
    "server/knowledge/app/source_sync_notion.py": 1,
    # _without_transcript's wait on an unreadable media route: the Loom-written text of a
    # capabilities read's ExtractorUnavailable: an exception's type, or of the service's answer
    # its status or 20 characters of its encoding header, as source_sync.py's wait keeps it.
    "server/knowledge/app/source_sync_recording.py": 4,
    # _check_key_patterns: compile_caller_regex's refusal of the caller's own key pattern,
    # Loom-written around RE2's fragment of that pattern, as reference_rules.py's.
    "server/knowledge/app/source_unfurl.py": 1,
    # _store_refusals' PermissionMissing: Loom-written, it names the read a github
    # installation lacks and how to grant it, and quotes nothing the upstream answered.
    "server/knowledge/app/sources.py": 6,
    "server/knowledge/app/upload_routes.py": 3,
    # A put's recording options (`MediaOptionsInvalid`) and its transcript's form
    # (`TranscriptInvalid`): Loom-written, each names a field or a path and quotes no value.
    "server/knowledge/app/worker_originals.py": 2,
    "server/knowledge/app/writes.py": 1,
    "server/knowledge/domain/datasets.py": 2,
    # a string check: `_target`'s ValueError is one of two Loom-written words, and the
    # word only picks the counter a dropped value is counted under.
    "server/knowledge/domain/declared_links.py": 1,
    # a string check: the ValueError of a person or an address is compared with one
    # Loom-written word, which only picks the reason the value is dropped under.
    "server/knowledge/domain/facets.py": 1,
    # TranscriptInvalid's text: Loom-written, a field's path and what it must be, never its value
    "server/knowledge/domain/media.py": 2,
    "server/knowledge/domain/query.py": 1,
    # compile_caller_regex's refusal of the rule's own pattern, Loom-written around RE2's
    # fragment of that pattern
    "server/knowledge/domain/reference_rules.py": 1,
    "server/knowledge/domain/transcript_upload.py": 3,
    # Unmapped.parameter: the name of a property in the caller's own spec, quoted in the
    # refusal's `field` and `detail`.
    "server/live/app/engines/mapped.py": 1,
    # PromqlUnreadable: Loom-written, fixed words with a bracket and a position in the
    # template's own query, or Loom's own length bound, and none of the query's other text.
    "server/live/domain/promql.py": 2,
    "server/memory/app/apply.py": 1,
    "server/memory/app/blacklist.py": 1,
    # MemoryProtectedError's `memory_key`: a key of the caller's own batch, added to the
    # keys the next pass skips.
    "server/memory/app/bulk_set.py": 1,
    # A leg's failure in the pass's error list (`PassResult.failed`): the link worker and
    # `code.refresh` only log the list, and the pass's outcome holds its length alone.
    "server/memory/app/code_link_deps.py": 1,
    "server/memory/app/code_link_policy.py": 2,
    "server/memory/app/code_link_recheck.py": 1,
    "server/memory/app/code_links.py": 2,
    "server/memory/app/conflict_resolver.py": 2,
    "server/memory/app/consolidate.py": 1,
    "server/memory/app/curation.py": 1,
    "server/memory/app/extract/handler.py": 2,
    "server/memory/app/extract/parse.py": 1,
    "server/memory/app/extract/typed.py": 2,
    "server/memory/app/procedure.py": 1,
    "server/memory/app/procedure_evolve.py": 1,
    "server/memory/app/reembed.py": 1,
    "server/memory/app/reextract.py": 1,
    "server/memory/app/rerank.py": 1,
    "server/memory/app/search/pg_validation.py": 1,
    "server/memory/app/sensitivity_sweep.py": 1,
    "server/memory/app/session_outcomes.py": 2,
    "server/memory/app/trajectory_notes.py": 5,
    # compile_caller_regex's refusal of an entity kind's own key pattern, Loom-written
    # around RE2's fragment of that pattern
    "server/memory/domain/entity_kinds.py": 1,
    "server/memory/domain/record_constraints.py": 1,
    # MemoryProtectedError's `refused_action`: one of the action words Loom names a
    # refused change by, as a metric's label.
    "server/memory/store/protection_gate.py": 1,
    "server/memory/workers/code_links.py": 1,
    "server/memory/workers/conflict_resolver.py": 3,
    "server/memory/workers/embedding.py": 1,
    "server/memory/workers/observe_extract.py": 2,
    "server/memory/workers/orphan_vector_reconcile.py": 4,
    "server/memory/workers/structured_profile.py": 1,
    # load's YAML error quotes the operator's own census file (a line, a column, a snippet),
    # and only `loom contracts` prints it, to the operator who ran it.
    "server/operations/consumer_census.py": 1,
    "server/settings/_env.py": 4,
    "server/settings/_file.py": 1,
    "server/settings/catalog.py": 1,
    "server/storage/retention_overrides.py": 1,
    "server/tasks/store/repo.py": 1,
    "server/tracker/app/contract.py": 1,
    "server/tracker/app/dupcheck_fit.py": 1,
    "server/tracker/app/onboarding.py": 5,
    "server/tracker/app/source.py": 1,
    "server/tracker/app/sources.py": 7,
    "server/tracker/app/test_signal.py": 3,
    "server/tracker/domain/contract.py": 1,
    "server/tracker/domain/mapping.py": 5,
    "server/tracker/domain/sources.py": 1,
    "server/tracker/store/source/base.py": 1,
    "server/tracker/store/source/qa_intel.py": 1,
    "server/tracker/workers/embed.py": 2,
    "server/tracker/workers/links.py": 2,
    "server/tracker/workers/test_daily.py": 2,
    # IdentityIncompleteError's own message, Loom-written, raised again with the remedy
    # and the code namespaces the token reads: the text the refusal answers anyway.
    "server/transport/gates.py": 1,
    "server/transport/http.py": 1,
    # AuthUnavailable's wait, an integer, and BotFlagsPending's Loom-written text, which
    # names the bot's flags this server does not enforce.
    "server/transport/tenancy_gate.py": 2,
    # run_pass: AuditKeyGone's text is the audit key's id, which Loom wrote.
    "server/workers/governance_journal_drainer.py": 1,
}


def _is(node: ast.AST, names: frozenset[str]) -> bool:
    """`node` is the caught exception (`names` holds its name and the handler's aliases
    of it), or an attribute, item, unpacking or walrus of it (`e.stderr`, `e.args[0]`,
    `*e.args`), or picks it (`e.__cause__ or e`, `e if x else ""`, `getattr(e, "msg")`,
    `map(str, e.args)`)."""
    while isinstance(node, ast.Attribute | ast.Subscript | ast.Starred | ast.NamedExpr):
        node = node.value
    if isinstance(node, ast.BoolOp):
        return any(_is(v, names) for v in node.values)
    if isinstance(node, ast.IfExp):
        return _is(node.body, names) or _is(node.orelse, names)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id in ("getattr", "map", "list", "tuple", "sorted"):
            return any(_is(a, names) for a in node.args)
    return isinstance(node, ast.Name) and node.id in names


def _holds(node: ast.AST, names: frozenset[str]) -> bool:
    """`node` is the caught exception or a part of it, or a tuple, list or dict holding
    one."""
    if isinstance(node, ast.Tuple | ast.List):
        return any(_is(i, names) for i in node.elts)
    if isinstance(node, ast.Dict):
        return any(v is not None and _is(v, names) for v in node.values)
    return _is(node, names)


def _formats_the_handled_exception(node: ast.Call) -> bool:
    """`traceback.format_exc()` and its kin (`print_exc(file=...)`,
    `TracebackException.from_exception(e)`, `format_exc()` imported by name),
    `sys.exc_info()` and `sys.exception()`: the exception being handled, whether or not
    the handler named it."""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in ("format_exc", "format_exception", "print_exc", "exc_info")
    if not isinstance(func, ast.Attribute):
        return False
    owner = func.value
    if isinstance(owner, ast.Attribute) and owner.attr == "TracebackException":
        return True
    if not isinstance(owner, ast.Name):
        return False
    if owner.id == "traceback":
        return func.attr.startswith(("format_", "print_")) or func.attr == "TracebackException"
    return owner.id == "sys" and func.attr in ("exc_info", "exception")


def _quotes(node: ast.AST, names: frozenset[str]) -> bool:
    """`node` formats the caught exception or a part of it: `{e}`, `str(e)`, `repr(e)`,
    `ascii(e)`, `format(e)`, `e.__str__()`, `... % e` (or a tuple or a dict holding it),
    `"...".format(e)`, `.format_map({...: e})`, `", ".join(e.args)`, or reads the
    exception being handled (`traceback.format_exc()`, `sys.exc_info()`)."""
    if isinstance(node, ast.FormattedValue):
        return _is(node.value, names)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return _holds(node.right, names)
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name) and func.id in ("str", "repr", "ascii", "format"):
        return bool(node.args) and _is(node.args[0], names)
    if not isinstance(func, ast.Attribute):
        return _formats_the_handled_exception(node)
    if func.attr in ("format", "format_map", "join"):
        args = [*node.args, *(k.value for k in node.keywords)]
        return any(_holds(a, names) for a in args)
    if func.attr in ("__str__", "__repr__", "__format__"):
        return _is(func.value, names)
    return _formats_the_handled_exception(node)


def _aliases(handler: ast.ExceptHandler) -> frozenset[str]:
    """The caught exception's name and every name the handler binds to it or a part of
    it (`err = e`, `cause = e.__cause__`, `err: Exception = e`, `(err := e)`,
    `err, n = e, 1`, `for a in e.args`, `[... for a in e.args]`); empty for a handler
    without `as`."""
    if handler.name is None:
        return frozenset()
    names = {handler.name}
    for node in ast.walk(handler):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign | ast.NamedExpr):
            targets, value = [node.target], node.value
        elif isinstance(node, ast.For | ast.comprehension):
            # `for a in e.args`: each item is a part of the exception.
            if _is(node.iter, frozenset(names)):
                names.update(n.id for n in ast.walk(node.target) if isinstance(n, ast.Name))
            continue
        else:
            continue
        if _is(value, frozenset(names)):
            names.update(t.id for t in targets if isinstance(t, ast.Name))
        # `err, n = e, 1`: each name bound to a part of the exception.
        for target in targets:
            if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple):
                pairs = zip(target.elts, value.elts, strict=False)
                names.update(
                    t.id for t, v in pairs if isinstance(t, ast.Name) and _is(v, frozenset(names))
                )
    return frozenset(names)


def _is_logging(node: ast.AST) -> bool:
    """A call on a logger (`log.warning(...)`, `logger.exception(...)`)."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _LOGGING
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in _LOGGERS
    )


def _outside_logging(node: ast.AST) -> Iterator[ast.AST]:
    """`node` and its descendants, nested functions and lambdas included, without
    logging calls."""
    yield node
    for child in ast.iter_child_nodes(node):
        if _is_logging(child):
            continue
        yield from _outside_logging(child)


def _counts() -> dict[str, int]:
    out: dict[str, int] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith("server/cli/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for handler in ast.walk(tree):
            if not isinstance(handler, ast.ExceptHandler):
                continue
            names = _aliases(handler)
            for stmt in handler.body:
                for node in _outside_logging(stmt):
                    if _quotes(node, names):
                        out[rel] = out.get(rel, 0) + 1
    return out


def test_no_new_code_keeps_the_text_of_the_exception_it_caught() -> None:
    report = ratchet.compare(BASELINE, _counts())
    assert not report.regressions, (
        "code inside `except ... as e` formats `e` outside a logging call "
        f"(use caller_text(e) and log the text): {report.regressions}"
    )
    assert not report.decreases, f"lower BASELINE to match: {report.decreases}"


def test_the_scan_counts_each_shape_and_skips_only_logger_calls() -> None:
    src = """
try:
    pass
except Exception as e:
    a = f"x {e}"
    b = "x %s" % e
    c = "x {}".format(e)
    d = "x %s %s" % (1, e)
    out.append(str(e))
    log.warning("kept in the log: %s", e)
    logger.exception("kept in the log")
    emitter.warning("not a logger %s" % e)
    g = f"x {e.stderr}"
    h = f"%s {1}" % e
    i = "x %(e)s" % {"e": e.args[0]}
    err = e
    j = f"x {err}"
    k = "x {}".format(*e.args)
    m = ", ".join(e.args)
    n = e.__str__()
    o = traceback.format_exc()
    code = e.code
    p = f"x {code}"
    first, n = e.args[0], 1
    hh = f"x {first}"
    ii = ", ".join(str(a) for a in e.args)
    jj = [f"{arg}" for arg in e.args]
    for part in e.args:
        out.append(f"{part}")
    kk = traceback.print_exc(file=buf)
    ll = "".join(traceback.TracebackException.from_exception(e).format())
    mm = format_exc()
    q = format(e)
    r = ascii(e)
    t = "{x}".format_map({"x": e})
    u = FMT % e
    ann: Exception = e
    v = f"x {ann}"
    w = f"x {(walrus := e)}"
    y = f"x {walrus}"
    z = lambda: f"x {e}"
    aa = sys.exc_info()
    bb = f"x {e.__cause__ or e}"
    cc = f"x {e if verbose else ''}"
    dd = f"x {getattr(e, 'msg', '')}"
    ee = ", ".join(map(str, e.args))
    ff = f"x {type(e).__name__}"
    gg = f"x {caller_text(e)}"
"""
    handler = next(n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.ExceptHandler))
    names = _aliases(handler)
    assert names == {"e", "err", "ann", "walrus", "code", "first", "a", "arg", "part"}
    found = [n for st in handler.body for n in _outside_logging(st) if _quotes(n, names)]
    assert len(found) == 35


def test_a_handler_without_a_name_is_scanned_for_the_exception_it_handles() -> None:
    src = """
try:
    pass
except Exception:
    a = traceback.format_exc()
    b = f"x {sys.exception()}"
    c = "plain"
"""
    handler = next(n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.ExceptHandler))
    names = _aliases(handler)
    assert names == frozenset()
    found = [n for st in handler.body for n in _outside_logging(st) if _quotes(n, names)]
    assert len(found) == 2
