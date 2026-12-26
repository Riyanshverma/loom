"""`loom instance export`: one deployment's orgs as a consolidation bundle.

The export runs where the source deployment's servers run, with their settings, and only
reads. Each section is the rows of one kind for the selected orgs. Embeddings, the code
index, caches, traces and rollups are left out: the target builds them again, and the
manifest lists the repositories and sources whose owners register them again.

What is never exported: tokens (none are stored), signing keys, the connected accounts'
encrypted credentials, provider settings, runtime overrides. Password hashes of accounts
are exported (argon2id, no deployment secret mixed in), so the bundle is as sensitive as
the accounts table: it is written with owner-only permissions.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from server.assistant.store import feedback as answer_feedback
from server.auth import (
    namespace_labels,
    pg_machines,
    pg_revocation,
    pg_scim,
    pg_service_accounts,
    pg_sso_links,
)
from server.auth.revocation import SCIM_PREFIX
from server.cli.instance_bundle import BundleWriter, TransferRefused
from server.core import label_scope, pg, pg_code_repos, pg_grants, pg_namespace_types, pg_registry
from server.core.ch import decision_reads, decision_settings, sequential_reads
from server.core.ch_stream import stream_rows
from server.core.grant_sql import LIVE_GRANT
from server.core.naming import SHADOW_SUFFIX, shadow_of
from server.core.shielded import in_thread
from server.erasure.domain.ledger_sql import LIVE_SESSION_ROWS
from server.erasure.store import outside_rows
from server.identity.domain.deployment_shapes import shape_of
from server.identity.domain.instance_map import org_refusal, quoted
from server.identity.domain.skill_state import fold
from server.knowledge.domain import org_identity, turn_liveness
from server.knowledge.domain.reports import OPEN_STATES
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import (
    composites,
    document_rules,
    legal_holds,
    pg_corrections,
    pg_sources,
)
from server.memory.app.search_pages import PAGE_PREFIX
from server.memory.domain.entity_identity import PERSON_KINDS
from server.memory.domain.set_chunk_session import SESSION_PREFIX
from server.memory.domain.temporal_sql import TYPE_HOLDER_SQL
from server.memory.domain.trust import subject_of
from server.memory.store import change_requests, pg_record_schemas, stewardship
from server.settings import settings

# SCIM's revocation key prefix as a SQL literal: its NUL escaped, as ClickHouse reads it.
_SCIM = SCIM_PREFIX.replace("\x00", "\\0")
# The subjects among {lowered} revoked outright, by an operator or by SCIM and under any
# case (grants fold case), read through `revoked_among`.
REVOKED = (
    f"SELECT lowerUTF8(replaceOne(jti, '{_SCIM}', '')) AS subject, reason "
    "FROM loom.revoked_tokens FINAL "
    f"WHERE lowerUTF8(replaceOne(jti, '{_SCIM}', '')) IN {{lowered:Array(String)}} "
    "AND issued_before IS NULL AND expires_at > now()"
)
# The revocations in one org whose key lower-cased is among {keys} (`revocation.in_org_key`
# of an org and a subject, lower-cased), revoked outright, each with its key as stored, for
# `org_revoked`.
_REVOKED_IN_ORG = (
    "SELECT jti AS key, reason FROM loom.revoked_tokens FINAL "
    "WHERE lowerUTF8(jti) IN {keys:Array(String)} "
    "AND issued_before IS NULL AND expires_at > now()"
)
# The registry rows naming one of {emails} (lower-cased) as their contact, in any org
# and any state (a deleted row keeps it), each with its org, for `revocations`.
_NAMING = (
    "SELECT lowerUTF8(contact_email) AS email, org, namespace, owner_email, active "
    "FROM loom.namespaces FINAL WHERE lowerUTF8(contact_email) IN {emails:Array(String)}"
)
# The SCIM users among {ids} (`scim.user_id` of an email) it deactivated, deleted ones too,
# as `scim.any_deactivated` reads them, through `_deactivated`.
_DEACTIVATED = "SELECT id FROM loom.scim_users FINAL WHERE id IN {ids:Array(String)} AND active = 0"
PG_PAGE = 5000  # not a setting: rows per Postgres read; every size reads the same rows


# A knowledge source's copy that a source registered there writes again, or one removed
# with its copies retires: it keeps only its own copies, those its `source:<name>` tag
# (`source_tag`) marks (`source_sync.ours`), of a source of {orgs} that is registered or
# removed with its copies to retire. A recording source lists its last weeks only and its
# transcripts are settled when written, so its copies move, as do those of a source removed
# with its copies kept, which no source writes again.
def _resynced(tags: str) -> str:
    return (
        "actor = {sync:String} AND JSONExtractString(metadata, 'source_kind') != 'recording' "
        f"AND hasAny(arrayMap(t -> concat(org, '/', namespace, '/', t), tags), {tags})"
    )


_RESYNCED = _resynced(
    "(SELECT groupArray(concat(org, '/', namespace, '/source:', name)) "
    "FROM loom.knowledge_sources FINAL WHERE org IN {orgs:Array(String)} "
    "AND (active OR pending_delete))"
)
# Under the Postgres authority the registry is a Postgres table, so its tags are read there
# and bound as {resynced}.
_PG_RESYNCED = _resynced("{resynced:Array(String)}")


async def _resynced_tags(orgs: list[str]) -> dict[str, Any]:
    """The {resynced} parameter of `_PG_RESYNCED`, under the Postgres authority only."""
    if not pg.enabled():
        return {}
    return {"resynced": await pg_sources.resynced_tags(orgs)}


async def _deployment_id(ch: Any) -> str:
    row = await ch.query_one("SELECT deployment_id FROM loom.storage_authority FINAL LIMIT 1")
    if not row or not row.get("deployment_id"):
        raise TransferRefused("this ClickHouse records no deployment id: start a server on it once")
    return str(row["deployment_id"])


async def _migrations(ch: Any) -> dict[str, list[str]]:
    """The migration files each store of this deployment applied."""
    from server.core import pg

    rows = await ch.query_all("SELECT filename FROM loom._migrations FINAL")
    out = {"clickhouse": sorted(str(r["filename"]).rstrip("\x00") for r in rows)}
    if pg.enabled():
        held = await pg.fetch("SELECT filename FROM loom.pg_migrations")
        out["postgres"] = sorted(str(r["filename"]) for r in held)
    return out


async def _erasures(ch: Any, orgs: Sequence[str]) -> list[dict[str, Any]]:
    """Every erasure of `orgs`, completed ones too (they expire after 90 days), a session
    saga's for 6 days (`LIVE_SESSION_ROWS`: an older checkpoint its TTL left is not one)."""
    rows: list[dict[str, Any]] = await ch.query_all(
        f"""
        SELECT toString(id) AS id, org, scope_type, toString(status) AS state
        FROM loom.erasure_requests FINAL
        WHERE org IN {{orgs:Array(String)}} AND {LIVE_SESSION_ROWS}
        """,
        params={"orgs": list(orgs)},
    )
    return rows


def _listed(rows: list[dict[str, Any]]) -> str:
    return ", ".join(f"{r['id']} ({r['org']} {r['scope_type']}, {r['state']})" for r in rows)


async def refuse_unfinished_erasures(ch: Any, orgs: Sequence[str]) -> set[str]:
    """An export reads rows an unfinished erasure may still delete, and the target would
    keep them: finish or settle every erasure of the selected orgs first. Returns the ids
    of all their erasures, for `refuse_new_erasures`."""
    rows = await _erasures(ch, orgs)
    if unfinished := [r for r in rows if r["state"] != "completed"]:
        raise TransferRefused(
            f"erasures that have not completed reach the selected orgs: {_listed(unfinished)}. "
            "Export once each completes "
            "(loom erasure-re-verify lists the failed ones; --resume runs them again)."
        )
    return {r["id"] for r in rows}


async def refuse_new_erasures(ch: Any, orgs: Sequence[str], seen: set[str]) -> None:
    """An erasure of the selected orgs that is not in `seen`, whatever its status and
    whenever it was stamped, may have deleted rows the export read after the first check."""
    if new := [r for r in await _erasures(ch, orgs) if r["id"] not in seen]:
        raise TransferRefused(
            f"erasures requested while the export read reach the selected orgs: {_listed(new)}. "
            "The bundle may hold what they delete: export again once each completes."
        )


async def refuse_unpublished_documents(selected: dict[str, list[str]]) -> None:
    """Under the Postgres authority the documents are read from their ClickHouse
    projection: a commit whose publication is owed would be missed, or a deleted head
    moved. Export once every selected namespace's deliveries settle."""
    from server.core import pg
    from server.knowledge.store import pg_documents

    if not pg.enabled():
        return
    owed = []
    for org, names in selected.items():
        for ns in names:
            pending, parked = await pg_documents.unpublished(org, ns)
            if pending or parked:
                owed.append(f"{org}/{ns} ({pending} owed, {parked} parked)")
    if owed:
        raise TransferRefused(
            "document publications have not finished: " + ", ".join(owed) + ". Stop writes "
            "and export once they settle (parked ones need the delivery worker's repair)."
        )


def select_namespaces(
    rows: list[dict[str, Any]],
    grants: list[dict[str, Any]],
    wanted: list[str] | None,
) -> dict[str, list[str]]:
    """Per org, the namespaces the bundle carries: every exported namespace, or the
    `wanted` ones together with the accounts that own them or hold grants on them, by
    handle or by contact email, so the plan can place every subject they name: on the
    source, single sign-on by an account's contact email reaches that account (a link's
    email is the contact of the account it links). A stored owner or subject is folded as
    the gate folds it (`gate_fold`), and matched to each spelling the gate holds for an
    account (`gate_keys`)."""
    from server.cli.instance_plan import exported_namespace

    out: dict[str, set[str]] = {}
    for r in rows:
        if exported_namespace(r) and (wanted is None or r["namespace"] in wanted):
            out.setdefault(str(r["org"]), set()).add(str(r["namespace"]))
    if wanted is not None:
        for org, brought in _accounts_named(rows, grants, out).items():
            out.setdefault(org, set()).update(brought.keys())
    return {org: sorted(names) for org, names in out.items()}


def _accounts_named(
    rows: list[dict[str, Any]],
    grants: list[dict[str, Any]],
    chosen: Mapping[str, Collection[str]],
) -> dict[str, dict[str, list[str]]]:
    """Per org, each account that owns a namespace of `chosen` or holds a grant on one, by
    handle or by contact email, with those namespaces, sorted (`select_namespaces`)."""
    from server.cli.instance_plan import exported_namespace, gate_fold, gate_keys, is_account

    named: dict[str, dict[str, set[str]]] = {}  # org → folded subject → namespaces
    for r in rows:
        if r["namespace"] in chosen.get(str(r["org"]), ()):
            subject = gate_fold(str(r.get("owner_email") or ""))
            named.setdefault(str(r["org"]), {}).setdefault(subject, set()).add(r["namespace"])
    for g in grants:
        if g["namespace"] in chosen.get(str(g["org"]), ()):
            subject = gate_fold(str(g["subject"]))
            named.setdefault(str(g["org"]), {}).setdefault(subject, set()).add(g["namespace"])
    out: dict[str, dict[str, list[str]]] = {}
    for r in rows:
        org, name = str(r["org"]), str(r["namespace"])
        if not (is_account(r) and exported_namespace(r)):
            continue
        spelled = gate_keys(name) | gate_keys(str(r.get("contact_email") or ""))
        by = {n for key in spelled - {""} for n in named.get(org, {}).get(key, ())}
        if by:
            out.setdefault(org, {})[name] = sorted(by)
    return out


def _write(w: BundleWriter, section: str, rows: Iterable[dict[str, Any]]) -> None:
    with w.section(section) as sink:
        for r in rows:
            sink.write(r)


async def _table(
    w: BundleWriter,
    ch: Any,
    section: str,
    sql: str,
    params: dict[str, Any],
    keep: Callable[[Mapping[str, Any]], bool] | None = None,
) -> None:
    await _section(w, section, stream_rows(ch, sql, params), keep)


async def _section(
    w: BundleWriter,
    section: str,
    rows: AsyncIterator[Mapping[str, Any]],
    keep: Callable[[Mapping[str, Any]], bool] | None = None,
) -> None:
    """Each of `rows` that `keep` keeps (every one without it), written as `section`."""
    with w.section(section) as sink:
        async for r in rows:
            if keep is None or keep(r):
                sink.write(r)


async def revocations(ch: Any, named: Collection[tuple[str, str]]) -> list[dict[str, Any]]:
    """The deployment's outright refusals of the (org, key) pairs `named` (keys lower-cased),
    each row with the `org` it holds in (`instance_plan.Refusals`): '' for a revocation of
    the key itself and for each email among them its single sign-on refuses, read as its
    sign-in reads them (`server.auth.oauth._account_for`); "Revoked accounts" in
    docs/operations/consolidation.md lists the cases. Every org is read: single sign-on
    may make the account in one the export cannot know (`jit._provision_jit`). A pair's
    org also revokes in itself alone and, under the Postgres authority, deactivates with
    its own SCIM token (`revocation.scim_org`): such a row names that org. The export
    carries the source's (`_revocation_keys`); the import reads the target's."""
    from server.auth import scim
    from server.auth.revocation import scim_org
    from server.cli.instance_plan import is_email
    from server.core.ch_params import chunks

    keys = sorted({k for _, k in named})
    emails = [k for k in keys if is_email(k)]
    own = {(org, k) for org, k in named if scim_org(org)}
    pairs = set(named)
    naming: dict[str, list[tuple[bool, str, set[str]]]] = {}
    found: list[Mapping[str, Any]] = []
    if pg.enabled():
        # Folded here: Postgres' lower() under the "C" collation folds ASCII letters only.
        wanted_emails = set(emails)
        named_rows = pg_registry.walk(
            ("contact_email", "owner_email", "active"), "contact_email <> ''"
        )
        async for head in named_rows:
            if (email := str(head["contact_email"]).lower()) in wanted_emails:
                found.append({**head, "email": email})
    else:
        for part in chunks(emails):
            found += await ch.query_all(_NAMING, params={"emails": part})
    for r in found:
        subjects = {str(r["namespace"]).lower(), str(r["owner_email"]).lower()} - {""}
        naming.setdefault(str(r["email"]), []).append((bool(r["active"]), str(r["org"]), subjects))
    reached = {(org, s) for rows in naming.values() for _, org, subjects in rows for s in subjects}
    revoked = await revoked_among(ch, sorted(set(keys) | {s for _, s in reached}))
    gone = {str(r["subject"]) for r in revoked}
    by_org = await org_revoked(ch, pairs | reached)
    refused: dict[tuple[str, str], str] = {}
    users = {("", scim.user_id(e)): ("", e) for e in emails}
    users |= {(org, scim.user_id(k, org)): (org, k) for org, k in own if is_email(k)}
    for user in await _deactivated(ch, sorted(users)):
        refused[users[user]] = "deactivated by the org's SCIM" if user[0] else "deactivated by SCIM"
    for email, rows in naming.items():
        # Two active rows naming one address: either one revoked refuses it.
        deciding = [(org, s) for active, org, s in rows if active] or [
            (org, s) for _, org, s in rows
        ]
        if any(s & gone for _, s in deciding):
            refused.setdefault(("", email), "the contact of a revoked row")
        for org, s in deciding:
            # Revoked in its org alone, or by its org's own SCIM token: the address is refused
            # in that org alone.
            if (org, email) in pairs and any((org, x) in by_org for x in s):
                refused.setdefault((org, email), "the contact of a revoked row")
    wanted = set(keys)
    out: dict[tuple[str, str], str] = {}
    for r in revoked:
        if r["subject"] in wanted:
            pair, why = ("", str(r["subject"])), str(r["reason"])
            # An operator's and SCIM's rows of one subject fold to one: the least reason
            # keeps the bundle the same whatever order the store returns them in.
            out[pair] = min(out.get(pair, why), why)
    out |= {pair: why for pair, why in by_org.items() if pair in pairs}
    for pair, why in refused.items():
        out.setdefault(pair, why)
    return [{"org": org, "subject": k, "reason": why} for (org, k), why in sorted(out.items())]


async def org_revoked(ch: Any, named: Collection[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Those of the (org, key) pairs (keys lower-cased) revoked outright in the org alone, by
    a revocation there of the key in any case or by the org's own SCIM token
    (`revocation.scim_org`, under the Postgres authority alone), each with its reason, the
    least of two: from Postgres under the Postgres authority, `PG_PAGE` pairs a statement;
    else `_REVOKED_IN_ORG`, in parts one form field carries."""
    from server.auth.revocation import in_org_key, in_org_parts
    from server.core.ch_params import chunks

    wanted = set(named)
    pairs = sorted(wanted)
    if pg.enabled():
        rows = [
            r
            for start in range(0, len(pairs), PG_PAGE)
            for r in await pg_revocation.org_outright_among(pairs[start : start + PG_PAGE])
        ]
    else:
        keys = sorted({in_org_key(org, k).lower() for org, k in pairs})
        rows = []
        for part in chunks(keys):
            for r in await ch.query_all(_REVOKED_IN_ORG, params={"keys": part}):
                org, subject = in_org_parts(str(r["key"]))
                rows.append({"org": org, "subject": subject.lower(), "reason": r["reason"]})
    # Both stores match the key lower-cased whole, so a row may be of another org spelt with
    # other capitals: each row names its org as stored, and only an asked pair is kept.
    found: dict[tuple[str, str], str] = {}
    for r in rows:
        pair, why = (str(r["org"]), str(r["subject"])), str(r["reason"])
        if pair in wanted:
            found[pair] = min(found.get(pair, why), why)
    return found


async def _deactivated(ch: Any, users: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    """Those of the (org, id) SCIM users that are deactivated, org '' for the cell's: from
    Postgres under the Postgres authority, `PG_PAGE` users a statement; else `_DEACTIVATED`
    over the cell's, the only ones ClickHouse holds, in parts one form field carries."""
    from server.core.ch_params import chunks

    if pg.enabled():
        return [
            user
            for start in range(0, len(users), PG_PAGE)
            for user in await pg_scim.deactivated_among(users[start : start + PG_PAGE])
        ]
    ids = [uid for org, uid in users if not org]
    return [
        ("", str(r["id"]))
        for part in chunks(ids)
        for r in await ch.query_all(_DEACTIVATED, params={"ids": part})
    ]


async def revoked_among(ch: Any, lowered: Sequence[str]) -> list[dict[str, Any]]:
    """`REVOKED` over `lowered`, in parts one form field carries (`ch_params.chunks`); from
    Postgres under the Postgres authority, `PG_PAGE` subjects a statement."""
    from server.core.ch_params import chunks

    if pg.enabled():
        return [
            r
            for start in range(0, len(lowered), PG_PAGE)
            for r in await pg_revocation.outright_among(lowered[start : start + PG_PAGE])
        ]
    return [
        r for part in chunks(lowered) for r in await ch.query_all(REVOKED, params={"lowered": part})
    ]


async def _identity_sections(
    w: BundleWriter,
    ch: Any,
    orgs: list[str],
    selected: dict[str, list[str]],
    content: dict[str, list[str]],
) -> set[tuple[str, str]]:
    """The deployment's identity and settings rows of the orgs; returns each (org, subject)
    that wrote a policy, a guide revision or an identity decision the bundle carries."""
    from server.core import pg

    p: dict[str, Any] = {"orgs": orgs}
    in_orgs = "org IN {orgs:Array(String)}"
    # The namespaces of the orgs, kept here: a list of them could pass what one parameter
    # carries, and these tables hold an org's few rows per namespace. Per-type settings,
    # policies and guides come with a namespace's content, so the bundle that brings it
    # lands them (`instance_import._carry`); blacklist entries and single sign-on links
    # with its row.
    row_pairs = {(org, ns) for org, names in selected.items() for ns in names}
    content_pairs = {(org, ns) for org, names in content.items() for ns in names}

    def with_row(r: Mapping[str, Any]) -> bool:
        return (r["org"], r["namespace"]) in row_pairs

    def with_content(r: Mapping[str, Any]) -> bool:
        return (r["org"], r["namespace"]) in content_pairs

    writers: set[tuple[str, str]] = set()

    def written(*by: str) -> Callable[[Mapping[str, Any]], bool]:
        def keep(r: Mapping[str, Any]) -> bool:
            if with_content(r):
                for col in by:
                    if who := subject_of(str(r.get(col) or "")):
                        writers.add((str(r["org"]), who))
            return with_content(r)

        return keep

    if pg.enabled():
        _write(w, "namespace_types", filter(with_content, await pg_namespace_types.in_orgs(orgs)))
    else:
        await _table(
            w,
            ch,
            "namespace_types",
            f"SELECT * FROM loom.namespace_types FINAL WHERE {in_orgs}",
            p,
            with_content,
        )
    # A policy only restricts: carried as written, it never widens what a caller may do.
    await _table(
        w,
        ch,
        "namespace_policies",
        f"SELECT * FROM loom.namespace_policies FINAL WHERE {in_orgs} AND tombstoned_at IS NULL",
        p,
        written("created_by"),
    )
    await _table(
        w,
        ch,
        "namespace_guides",
        f"SELECT * FROM loom.namespace_guides WHERE {in_orgs}",
        p,
        written("updated_by"),
    )
    # The identity decisions people made about the namespace's names, a revoked one too:
    # nothing rebuilds them. The one-time pass's rows stay, and the import's resolver
    # builds a created namespace's alias map again.
    await _table(
        w,
        ch,
        "entity_decisions",
        f"SELECT * FROM loom.entity_decisions FINAL WHERE {in_orgs} "
        "AND kind IN {kinds:Array(String)}",
        {**p, "kinds": list(PERSON_KINDS)},
        written("actor", "revoked_by"),
    )
    if pg.enabled():
        await _section(w, "sso_links", pg_sso_links.export_rows(orgs), with_row)
    else:
        await _table(
            w,
            ch,
            "sso_links",
            f"SELECT * FROM loom.sso_links FINAL WHERE {in_orgs} AND linked = 1",
            p,
            with_row,
        )
    # Listed for their owners to set up again: credentials the source issued or encrypted,
    # and trust it placed in an outside issuer, never move.
    if pg.enabled():
        await _section(w, "service_accounts", pg_service_accounts.export_rows(orgs))
        await _section(w, "bots", pg_machines.export_rows(orgs))
    else:
        await _table(
            w,
            ch,
            "service_accounts",
            "SELECT org, name, sa_subject, kind, created_by, namespaces, roles "
            f"FROM loom.service_accounts FINAL WHERE {in_orgs} AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > now())",
            p,
        )
        await _table(
            w,
            ch,
            "bots",
            "SELECT org, name, issuer, ns_roles, updated_by FROM loom.machine_identities FINAL "
            f"WHERE {in_orgs} AND active",
            p,
        )
    await _table(
        w,
        ch,
        "connected_accounts",
        f"SELECT org, subject, kind FROM loom.connected_accounts FINAL WHERE {in_orgs} AND active",
        p,
    )
    # The namespaces' refusals, the org's, and the deployment-wide ones ('*'), which the
    # importer narrows to the namespaces it lands: a source's wider refusal is not the
    # target's to impose on namespaces it did not bring.
    await _table(
        w,
        ch,
        "blacklist",
        f"SELECT * FROM loom.blacklist FINAL WHERE ({in_orgs} OR org = '*') "
        "AND tombstoned_at IS NULL",
        p,
        lambda r: r["org"] == "*" or r["namespace"] == "*" or with_row(r),
    )
    return writers


def _revocation_keys(
    rows: Iterable[Any],
    grants: Iterable[Any],
    users: Iterable[tuple[str, str]],
    actors: Iterable[tuple[str, str]],
) -> list[tuple[str, str]]:
    """The (org, key) pairs the source may have revoked a subject the bundle brings under in
    its org, keys lower-cased as `REVOKED` compares them: each namespace's name (an
    account's) and owner, each grant's subject and each end user of the rows, an end user's
    under its org (`end_user_revocation_subject`), as no token's is revoked bare."""
    from server.core.principals import USER, end_user_revocation_subject

    named = {(str(r["org"]), str(r["namespace"])) for r in rows}
    named |= {(str(r["org"]), str(r["owner_email"])) for r in rows if r.get("owner_email")}
    named |= {(str(g["org"]), str(g["subject"])) for g in grants}
    named |= {(org, f"{USER}{user}") for org, user in users}
    named |= set(actors)
    keys: set[tuple[str, str]] = set()
    for org, s in named:
        key = end_user_revocation_subject(org, s) if s.lower().startswith(USER) else s
        keys.add((org, key.lower()))
    return sorted(keys)


Counts = dict[str, dict[str, dict[str, int]]]  # org → namespace → section → rows


def _count(counts: Counts, org: str, ns: str, section: str) -> None:
    per = counts.setdefault(org, {}).setdefault(ns, {})
    per[section] = per.get(section, 0) + 1


# How each refusal for what a bundle of this release does not carry ends: the operator
# exports the other namespaces and leaves the refused ones on the source.
_BY_NAME = "(--namespace, or namespaces in instance.export)"
_LEAVE_IT = f"Export any others by name {_BY_NAME} and leave this namespace on the source."


async def refuse_label_settings(
    selected: Mapping[str, Sequence[str]],
    content: Mapping[str, Sequence[str]],
    rows: list[dict[str, Any]],
    grants: list[dict[str, Any]],
) -> None:
    """A selected namespace with label settings refuses the export: the bundle carries no
    setting, so the target would serve to every reader a namespace with a default label,
    which the source's gate serves only to a request that holds its label. An account lands
    with every namespace of `content` it owns or holds a grant on, whether its own content
    moves or not: its refusal names those namespaces, the account's own among them when its
    content moves, since an export that names one refuses while the account keeps its
    settings."""
    for org, names in selected.items():
        configured = set(await namespace_labels.configured_names(org))
        if not (held := [ns for ns in names if ns in configured]):
            continue
        ns = held[0]
        said = f"{org}/{ns} holds label settings, which a bundle of this release does not carry"
        # The namespaces to export that bring the account, its own among them when its
        # content moves (an account owns itself); a namespace that is no account, alone.
        leave = _accounts_named(rows, grants, content).get(org, {}).get(ns) or [ns]
        if leave == [ns]:
            raise TransferRefused(f"{said}. {_LEAVE_IT}")
        why = (
            "an export brings that account with any namespace it owns or holds a grant on"
            if ns in content.get(org, ())
            else "the export brings that account because it owns or holds a grant on a "
            "namespace to export"
        )
        # Counted before the list: a job keeps the first 2000 characters.
        these = f"these {len(leave)} namespaces" if len(leave) > 1 else "this namespace"
        raise TransferRefused(
            f"{said}, and {why}. Export any others by name {_BY_NAME} and leave {these} on the "
            f"source: {', '.join(f'{org}/{n}' for n in leave)}."
        )


# The scopes a write into a namespace checks besides its users' org-wide ones
# (`memory.store.refusals._CH_SCOPE`).
_NAMESPACE_SCOPES = ("identity", "erased_identity", "namespace")


_IN_NAMESPACE_SCOPES = "scope_kind IN ({})".format(", ".join(f"'{s}'" for s in _NAMESPACE_SCOPES))


async def refuse_shadow_refusals(ch: Any, content: Mapping[str, Sequence[str]]) -> None:
    """Refuse when the derived shadow of a namespace in `content` holds a deletion refusal,
    naming each such namespace. A deletion that refuses a labelled memory's value again, as
    `memory.delete` does, records its refusal under the shadow, and so does a namespace or
    user erasure of the shadow's memories: each keeps a deleted value from being written
    there again. The bundle carries the shadow's memories (`_memories`) but the refusals of
    the namespace alone (`_deletion_refusals`, for the scopes it reads). One row per
    namespace is read from the memory authority: under Postgres its own table, since
    ClickHouse may lag a commit."""
    held = [
        f"{org}/{ns}"
        for org, names in content.items()
        for ns in names
        if await _holds_refusal(ch, org, shadow_of(ns))
    ]
    if held:
        total = sum(len(names) for names in content.values())
        # The count and the instruction come first: a job keeps the first 2000 characters.
        raise TransferRefused(
            "derived shadows, where writes whose label names a namespace or a person are "
            "stored, hold deletion refusals a bundle of this release does not carry for "
            f"{len(held)} of the {total} namespaces to export. Export any others by name "
            f"{_BY_NAME} and leave these on the source: {', '.join(held)}."
        )


async def _holds_refusal(ch: Any, org: str, namespace: str) -> bool:
    """Whether `namespace` holds a deletion refusal of the scopes a write into it checks.
    The answer decides whether rows exist, so the condition cache is off."""
    if pg.enabled():
        found = await pg.fetch_rows(
            "SELECT 1 FROM loom.memory_refusals WHERE org = $1 AND scope_value = $2 "
            f"AND {_IN_NAMESPACE_SCOPES} LIMIT 1",
            org,
            namespace,
        )
        return bool(found)
    rows = await ch.query_all(
        "SELECT 1 FROM loom.memory_refusals WHERE org = {org:String} "
        f"AND scope_value = {{ns:String}} AND {_IN_NAMESPACE_SCOPES} LIMIT 1",
        params={"org": org, "ns": namespace},
        settings=decision_settings(),
    )
    return bool(rows)


async def _memories(
    w: BundleWriter, ch: Any, selected: dict[str, list[str]], counts: Counts
) -> tuple[set[tuple[str, str]], set[tuple[str, str]], list[dict[str, Any]]]:
    """Every live head of each namespace and of its derived shadow, as the snapshot
    payload's rows (a labelled row with its entries, which place it on import) plus their
    org and namespace, then the namespaces their entries name (`_labels`); returns each
    (org, user id) of an end user they name, each (org, subject) of a verifier or locker,
    and the left-behind rows of the shadow rows it left out. A shadow row stays behind
    unless its label set is one the export read, before the rows, as carrying no per-item
    entries: the bundle carries a label as its entries alone, and the target would serve a
    row whose label carries items by them."""
    from server.core.naming import is_anonymous_user
    from server.identity.api.models import _SnapshotMemoryRow
    from server.memory.app import snapshot_rows as snap

    keep = _SnapshotMemoryRow.model_fields
    users: set[tuple[str, str]] = set()
    actors: set[tuple[str, str]] = set()
    named: dict[str, dict[str, set[str]]] = {}  # org → named namespace → exported ones
    left_out: list[dict[str, Any]] = []
    with w.section("memories") as sink:
        for org, names in selected.items():
            for ns, stored in ((n, s) for n in names for s in (n, shadow_of(n))):
                plain = await _plain_label_sets(ch, org, stored) if stored != ns else None
                behind = 0
                async for r in memory_heads(ch, org, stored):
                    if plain is not None and int(r.get("label_set_id") or 0) not in plain:
                        behind += 1
                        continue
                    sink.write({"org": org, "namespace": ns, **snap.snapshot_fields(r, keep)})
                    _count(counts, org, ns, "memories")
                    if not is_anonymous_user(user := str(r.get("user_id") or "")):
                        users.add((org, user))
                    for col in ("verified_by", "locked_by"):
                        if who := subject_of(str(r.get(col) or "")):
                            actors.add((org, who))
                    for name in _named(r):
                        named.setdefault(org, {}).setdefault(name, set()).add(ns)
                if behind:
                    left_out.append(
                        {"kind": "memories_with_items", "org": org, "namespace": ns, "n": behind}
                    )
    await _labels(w, named)
    return users, actors, left_out


async def _plain_label_sets(ch: Any, org: str, shadow: str) -> frozenset[int]:
    """The ids of the label sets of `shadow` that carry no items, read where the label sets
    live, as a decision with sequential consistency. A label set is stored before any row
    that carries it, so a row whose set is not among them carries items, or a set stored
    since."""
    from server.core.set_ids import u64

    if pg.enabled():
        if pg.unstorable((org, shadow)):
            return frozenset()
        rows = await pg.fetch(
            "SELECT label_set_id FROM loom.label_sets "
            "WHERE org = $1 AND namespace = $2 AND item_set_id = 0",
            org,
            shadow,
        )
        return frozenset(u64(int(r["label_set_id"])) for r in rows)
    with sequential_reads():
        rows = await ch.query_all(
            "SELECT label_set_id FROM loom.label_sets FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND item_set_id = 0",
            params={"org": org, "ns": shadow},
            settings=decision_settings(),
        )
    return frozenset(int(r["label_set_id"]) for r in rows)


def _named(row: Mapping[str, Any]) -> set[str]:
    """The namespaces a head's label entries and removals name; a person entry names none."""
    entries = (*(row.get("input_namespaces") or ()), *(row.get("reach_removed") or ()))
    return {label_scope.entry_namespace(e) for e in entries if not label_scope.is_person_entry(e)}


async def _labels(w: BundleWriter, named: Mapping[str, Mapping[str, set[str]]]) -> None:
    """Each namespace the exported rows' label entries and removals name, per org, with
    its incarnation now and the exported namespaces whose rows name it: an import moves an
    entry at that incarnation to the namespace's landing, and leaves a row with an entry of
    an earlier one, which no reader holds here, behind."""
    with w.section("labels") as sink:
        for org, by_name in sorted(named.items()):
            facts = await namespace_labels.facts(org, sorted(by_name))
            for name, of in sorted(by_name.items()):
                sink.write(
                    {
                        "org": org,
                        "namespace": name,
                        "incarnation": facts[name].incarnation,
                        "named_by": sorted(of),
                    }
                )


async def memory_heads(ch: Any, org: str, ns: str) -> AsyncIterator[dict[str, Any]]:
    """A namespace's live heads: from the authority under Postgres (ClickHouse may lag a
    committed delete), one streamed read of ClickHouse otherwise."""
    from server.core import pg
    from server.core.usage_counters import usage_join
    from server.memory.app.snapshot_rows import SNAPSHOT_SELECT
    from server.memory.store import pg_memory
    from server.memory.store.rows import identity_key

    if pg.enabled():
        after = None
        while True:
            page = await pg_memory.live_heads_in(org, ns, after=after, limit=PG_PAGE)
            for r in page:
                yield r
            if len(page) < PG_PAGE:
                return
            after = identity_key(page[-1])
    async for r in stream_rows(
        ch,
        f"SELECT toString(memory_id) AS memory_id, {SNAPSHOT_SELECT} FROM loom.memory FINAL "
        f"{usage_join('namespace')} "
        "WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL",
        {"org": org, "ns": ns},
    ):
        yield r


async def _documents(
    w: BundleWriter, ch: Any, selected: dict[str, list[str]], counts: Counts
) -> None:
    """Each namespace's live documents and the originals they serve. An original the
    source cannot read back fails the export: a bundle that silently drops it would leave
    the target serving 410 for a document the source still serves."""
    from server.knowledge.store import blobs

    originals: list[tuple[str, str, str, str]] = []
    with w.section("documents") as sink:
        for org, names in selected.items():
            resynced = await _resynced_tags([org])
            synced = _PG_RESYNCED if resynced else _RESYNCED
            for ns in names:
                # An end user's document stays behind: the writer takes its user from the
                # caller's token only, so the target could not erase it as theirs. So does
                # a synced copy while a source of its namespace writes it again or retires it
                # (`_RESYNCED`), and one that carries removals, which the writer would store
                # with none (`_NO_REMOVALS`).
                async for d in stream_rows(
                    ch,
                    "SELECT * FROM loom.documents FINAL WHERE org = {org:String} "
                    "AND namespace = {ns:String} AND superseded_at IS NULL AND user_id = '-' "
                    f"AND NOT ({synced}) AND {_NO_REMOVALS}",
                    {"org": org, "ns": ns, "sync": SYNC_WORKER_ACTOR, "orgs": [org], **resynced},
                ):
                    if d.get("blob_path") and not d.get("blob_erased_at"):
                        originals.append((org, ns, str(d["blob_path"]), str(d["source_uri"])))
                    sink.write(d)
                    _count(counts, org, ns, "documents")
    # Read after each stream is closed: a slow object read never stalls an open response.
    for org, ns, sha, uri in originals:
        stored = await blobs.locate(org, ns, sha, ch=ch)
        data = await blobs.read(org, ns, sha, stored=stored, ch=ch) if stored else None
        if data is None or await in_thread(w.original, data) != sha:  # a hash and a write
            raise TransferRefused(
                f"{org}/{ns} document {uri!r}: its original {sha} cannot be read back as "
                "stored; repair it or erase the document"
            )


# Not a setting: the addresses or erasures a refusal names.
_NAMED = 5


async def _refuse_owed_deletions(ch: Any, exported: dict[str, list[str]]) -> None:
    """Refuse while an exported namespace owes a deletion a legal hold kept back, or holds a
    copy a person erasure left outside its reach unjudged: the target would keep either.
    One refusal names every such namespace, so a second export leaves them all out.
    Decision reads."""
    owed: dict[str, list[str]] = {}
    unjudged: dict[str, list[str]] = {}
    for org, names in exported.items():
        for ns in names:
            with decision_reads():
                rows = await ch.query_all(
                    "SELECT source_uri FROM loom.documents FINAL WHERE org = {org:String} "
                    f"AND namespace = {{ns:String}}{legal_holds.WAITING_ON_HOLD} "
                    f"ORDER BY source_uri LIMIT {_NAMED}",
                    params={"org": org, "ns": ns},
                )
                left = await outside_rows.left_in(org, ns, limit=_NAMED, ch=ch)
            if rows:
                owed[f"{org}/{ns}"] = [repr(str(r["source_uri"])) for r in rows]
            if left:
                unjudged[f"{org}/{ns}"] = left
    if owed or unjudged:
        raise _owed_refusal(owed, unjudged, sum(len(names) for names in exported.values()))


def _owed_refusal(
    owed: dict[str, list[str]], unjudged: dict[str, list[str]], total: int
) -> TransferRefused:
    """Refuse the namespaces in `owed` (documents a held-back deletion still owes there)
    and `unjudged` (erasures that left copies there unjudged), of the `total` to export. A
    job keeps the first 2000 characters, so the remedies and the namespaces' names, each
    named once, come before what each holds."""
    said = []
    if owed:
        said.append(
            "An erasure or a removal a legal hold kept back still owes documents of "
            f"{_some(len(owed), total)}, and the target would keep what it deletes or "
            f"rewrites: export {_each(owed)} once those have run after its hold's release "
            "(`loom holds list --org <org> --namespace <ns> --include-released` names the "
            "holds, and `loom holds show <hold> --org <org> --namespace <ns> --waiting` "
            "lists what each keeps waiting)."
        )
    if unjudged:
        said.append(
            "A person erasure left copies that quote or name the person, which no confirmation "
            f"has judged, in {_some(len(unjudged), total)}, and the target would keep them "
            f"with no record that finds them: export {_each(unjudged)} once an admin whose "
            "reach holds it has confirmed the person's erasure again with the identifiers its "
            "first request gave (`erasure.list` with `person_email` finds a person's erasures "
            "by an email; an org admin's confirmation reaches every namespace). Copies left by "
            "an erasure that named the person by upstream ids alone are listed only by a "
            "preview that matches one of those ids in a namespace it searches, such as a "
            "namespace that holds a source of the id's kind, or a repository namespace for a "
            "login."
        )
    if set(owed) & set(unjudged):
        said.append(
            ("Export it" if total == 1 else "Where a namespace is counted in both, export it")
            + " once its deletions have run and its copies are judged."
        )
    leave = sorted(owed.keys() | unjudged.keys())
    these = f"these {len(leave)} namespaces" if len(leave) > 1 else "this namespace"
    held = "; ".join(f"{where} ({_held(owed.get(where), unjudged.get(where))})" for where in leave)
    return TransferRefused(
        f"{' '.join(said)} Export any others by name {_BY_NAME} and leave {these} on the "
        f"source: {', '.join(leave)}. Found: {held}."
    )


def _some(n: int, total: int) -> str:
    """`n` of the `total` namespaces to export, or the namespace when it is the only one."""
    if total == 1:
        return "the namespace to export"
    return f"{n} of the {total} namespaces to export"


def _each(names: Collection[str]) -> str:
    """What a remedy calls the namespaces it covers: `it` for one, `each` for several."""
    return "it" if len(names) == 1 else "each"


def _held(documents: list[str] | None, erasures: list[str] | None) -> str:
    """What one refused namespace holds: the documents a held-back deletion still owes, and
    the erasures that left copies there unjudged."""
    parts = [f"documents owed: {', '.join(documents)}"] if documents else []
    if erasures:
        parts.append(f"erasures: {', '.join(erasures)}")
    return "; ".join(parts)


# A refusal row's columns, as the bundle carries them.
REFUSAL_COLUMNS = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "scope_kind",
    "scope_value",
    "actor",
    "source_class",
    "kind",
    "units",
    "digest",
    "created_at",
)


async def _deletion_refusals(w: BundleWriter, ch: Any, content: dict[str, list[str]]) -> None:
    """Every deletion refusal a write into an exported namespace checks: those of the
    namespace and of its users there, and the org-wide ones of a user erasure. From the
    memory authority: Postgres stores them beside canonical memory."""
    from server.core import pg
    from server.core.ch_params import chunks

    cols = ", ".join(REFUSAL_COLUMNS)
    as_text = ", ".join(
        "toString(digest) AS digest" if c == "digest" else c for c in REFUSAL_COLUMNS
    )
    with w.section("memory_refusals") as sink:
        for org, names in content.items():
            if pg.enabled():
                # Hint rows stay behind: the importer's insert writes its own.
                async with pg.transaction() as conn:
                    async for r in conn.cursor(
                        f"SELECT {cols} FROM loom.memory_refusals WHERE org = $1 AND "
                        "kind <> 'unmarked' AND (scope_kind = 'user_id' OR "
                        "(scope_kind = ANY($2::text[]) AND scope_value = ANY($3::text[])))",
                        org,
                        list(_NAMESPACE_SCOPES),
                        names,
                        prefetch=PG_PAGE,
                    ):
                        sink.write(dict(r))
                continue
            p = {"org": org, "kinds": list(_NAMESPACE_SCOPES)}
            sql = f"SELECT {as_text} FROM loom.memory_refusals WHERE org = {{org:String}} AND "
            async for r in stream_rows(ch, sql + "scope_kind = 'user_id'", p):
                sink.write(r)
            for part in chunks(names):
                async for r in stream_rows(
                    ch,
                    sql + "scope_kind IN {kinds:Array(String)} "
                    "AND scope_value IN {names:Array(String)}",
                    {**p, "names": part},
                ):
                    sink.write(r)


# A type row whose row holds the value that gave it (`TYPE_HOLDER_SQL`), whatever its
# type; the reads count only the types the namespace accepts now. The memory rows are
# found by the identity the counted scope's type rows carry, `loom.memory`'s sort key,
# as the type read finds them. `_SCOPE` stands for that scope.
_SCOPE = "<scope>"
_TYPED_LIVE_VALUE = (
    "(memory_id, content_sha256) IN (SELECT memory_id, content_sha256 FROM loom.memory FINAL "
    "WHERE (org, namespace, agent, user_id, session_id, memory_key) IN ("
    "SELECT org, namespace, agent, user_id, session_id, memory_key FROM loom.entity_type_rows "
    f"WHERE {_SCOPE}) AND {TYPE_HOLDER_SQL})"
)
# A report that waits for an answer.
_OPEN_REPORTS = "(" + ", ".join(f"'{s}'" for s in OPEN_STATES) + ")"
# Each regression suite: a publish adds a revision, and only an erasure deletes one.
_SUITES = f"(SELECT DISTINCT org, namespace, suite FROM loom.knowledge_suites WHERE {_SCOPE})"
# Each change agents asked of a memory, by its rows as the open page groups them, to be
# read by `change_requests.OPEN`. The page also leaves out a change the memory's own state
# settled (`is_settled`), which the count does not read.
_CHANGES = (
    f"(SELECT org, namespace, {change_requests.OPEN_COLUMNS} "
    f"FROM loom.memory_change_requests FINAL WHERE {_SCOPE} "
    "GROUP BY org, namespace, memory_id, fingerprint)"
)
# Each stewardship target's newest assignment, to be read by `stewardship.STEWARDED`; a
# namespace row whose steward was cleared names nothing to set up again.
_ASSIGNMENTS = (
    f"(SELECT org, namespace, target_kind, {stewardship.ASSIGNMENT} "
    f"FROM loom.stewardship_events WHERE {_SCOPE} "
    "GROUP BY org, namespace, target_kind, target_key, agent)"
)
_STEWARDS = f"{stewardship.STEWARDED} AND (target_kind != 'namespace' OR tupleElement(a, 1) != '')"
# Each composite read's name with a version that serves or waits for approval.
_COMPOSITES = (
    "(SELECT DISTINCT org, namespace, name FROM loom.knowledge_composites FINAL "
    f"WHERE {_SCOPE} AND {composites.LIVE})"
)
# A document the import writes: `knowledge.upsert` labels the import's own write, so a
# document that carries removals (namespaces its readers lose) would land with none.
_NO_REMOVALS = "empty(reach_removed)"
# Stands for the derived shadows `_SHADOW_DOCUMENTS` reads: those of the exported
# namespaces, or every shadow of the selected orgs (`_shadow_scope`).
_SHADOW_SCOPE = "<shadow_scope>"
# The documents of the selected derived shadows, each under its target's name: a labelled
# document would land with no label, so none is exported. The inner read renames the
# stored name, since an alias `namespace` would stand for the column in its own WHERE.
_SHADOW_DOCUMENTS = (
    f"(SELECT org, substring(shadow, 1, length(shadow) - {len(SHADOW_SUFFIX)}) AS namespace, "
    "superseded_at FROM (SELECT org, namespace AS shadow, superseded_at FROM loom.documents "
    f"FINAL WHERE {_SHADOW_SCOPE}))"
)
# What the import does not write, counted per namespace: (kind, table, its live rows).
# `_SCOPE` in either stands for the count's scope. A test ties each table holding an org's
# rows to a section of the bundle, to a count here, or to why it is neither
# (tests/unit/test_instance_export_tables.py).
_LEFT_BEHIND = (
    # Content
    ("conversations", "loom.conversations", turn_liveness.stamp_sql()),
    ("session_briefs", "loom.session_briefs FINAL", "tombstoned_at IS NULL"),
    ("tasks", "loom.tasks FINAL", "is_deleted = 0"),
    ("shared", "loom.shared FINAL", "tombstoned_at IS NULL"),
    ("memory_records", "loom.memory_records FINAL", "tombstoned_at IS NULL"),
    ("memory_evidence", "loom.memory_evidence", "tombstoned_at IS NULL"),  # a key per insert
    # A session's verbatim chunks and digests, those `memory.import_evidence` wrote held
    # only here; `memory.export_evidence` pages both.
    (
        "verbatim_chunks",
        "loom.memory_chunks FINAL",
        f"tombstoned_at IS NULL AND NOT startsWith(session_id, '{SESSION_PREFIX}')",
    ),
    # A long value's chunks (`SESSION_PREFIX`): the import cuts none; it writes the value
    # whole.
    (
        "long_value_chunks",
        "loom.memory_chunks FINAL",
        f"tombstoned_at IS NULL AND startsWith(session_id, '{SESSION_PREFIX}')",
    ),
    ("session_digests", "loom.session_summaries FINAL", "tombstoned_at IS NULL"),
    # The operands `memory.bulk_set` wrote from an entry's `derived` list, append-only: one
    # its caller stated is held only here.
    ("derived_facts", "loom.derived_facts", "true"),
    ("working_memory", "loom.working_memory FINAL", "tombstoned_at IS NULL"),
    # An agent's offloaded context, the only copy, live until it expires. The search pages'
    # caches share the table under `PAGE_PREFIX`, a prefix an offload's key never takes.
    (
        "context_offloads",
        "loom.context_blobs FINAL",
        f"NOT startsWith(blob_key, '{PAGE_PREFIX}') AND tombstoned_at IS NULL "
        "AND expires_at > now()",
    ),
    ("memory_links", "loom.operator_edges FINAL", "tombstoned_at IS NULL"),
    ("memory_categories", "loom.memory_categories FINAL", "tombstoned_at IS NULL"),
    # Each regression suite, its drafts and results with it; skills are counted apart
    # (`_SKILL_ACTS`).
    ("suites", _SUITES, "true"),
    # A writer or a model gave them, so nothing rebuilds them; those of live values. A clear
    # row (type '') gives no type.
    ("entity_types", "loom.entity_type_rows FINAL", f"entity_type != '' AND {_TYPED_LIVE_VALUE}"),
    # The entity summaries search reads, which no module writes: the only copy.
    ("entity_summaries", "loom.entity_summaries FINAL", "tombstoned_at IS NULL"),
    # The relations a write stated beside its value or its extraction gave, each by its
    # link to a row that states it, which no import writes: an upper bound.
    ("graph_relations", "loom.entity_triple_rows FINAL", "true"),
    ("documents_of_end_users", "loom.documents FINAL", "superseded_at IS NULL AND user_id != '-'"),
    (
        "documents_with_removals",
        "loom.documents FINAL",
        f"superseded_at IS NULL AND user_id = '-' AND NOT ({_RESYNCED}) AND NOT {_NO_REMOVALS}",
    ),
    ("documents_labelled", _SHADOW_DOCUMENTS, "superseded_at IS NULL"),
    (
        "documents_of_sources",
        "loom.documents FINAL",
        f"superseded_at IS NULL AND user_id = '-' AND {_RESYNCED}",
    ),
    # Their catalogues and identity streams write them again.
    ("entity_records", "loom.entity_records FINAL", "state = 'live'"),
    # A pair names records left behind and hashes person keys under the source's entity
    # hash key: the target's suggestion pass and its admins write their own.
    ("entity_suggestions", "loom.entity_pairs FINAL", "decision_id = '' AND state = 'open'"),
    (
        "entity_address_decisions",
        "loom.entity_pairs FINAL",
        "decision_id != '' AND revoked_at IS NULL",
    ),
    # Work that waits for a person: each names rows by the source's ids and hashes, so the
    # target's people take it up again where it still applies.
    ("change_requests", _CHANGES, change_requests.OPEN),
    ("learnings", "loom.learnings_queue FINAL", "status = 'pending'"),
    # A correction its opener still has to finish: open, or its plan waiting for review or
    # applied in part (`corrections.resumable`).
    ("corrections", "loom.corrections FINAL", pg_corrections.WAITING),
    ("knowledge_reports", "loom.knowledge_reports FINAL", f"state IN {_OPEN_REPORTS}"),
    ("document_drafts", "loom.document_drafts FINAL", "state = 'open'"),
    (
        "memory_suggestions",
        "loom.memory_suggestions FINAL",
        "state = 'pending' AND expires_at > now64(3)",
    ),
    ("document_marks", "loom.document_open_marks FINAL", "tombstoned_at IS NULL"),
    # The sources a page's writer named in its fields (`derived_from`, `replaces`), each at
    # its revision here, for the writer to name again on the target; the import writes the
    # text, whose frontmatter declares the others again.
    (
        "document_links",
        "loom.document_links FINAL",
        "tombstoned_at IS NULL AND declared_by = 'field'",
    ),
    # The links a person or an agent asserted on an item, a finding's confirmation among
    # them, which no build writes again: they assert them again on the target. The links a
    # source's rules assert come back as the target derives each item's links.
    (
        "declared_links",
        "loom.item_links FINAL",
        "removed = 0 AND (startsWith(asserter, 'person:') OR startsWith(asserter, 'agent:'))",
    ),
    # The labels a person or automation gave an assistant answer, each the latest of its
    # labeler, not retracted, within the rows every read keeps (`retention` binds the live
    # setting): each names a run the source answered, which no import writes. An answer's
    # record and the online judge's rows are the source's own log. A label row is told by
    # its labeler's kind: the count's `kind` alias would stand for the column of that name.
    (
        "answer_labels",
        f"{answer_feedback.TABLE} FINAL",
        "labeler_kind IN ('person', 'automation') AND label != 'retracted' "
        f"AND {answer_feedback.LIVE_ROWS_SQL}",
    ),
    # Settings, for the owners to set up again
    ("extraction_policies", "loom.extraction_policies FINAL", "deleted = 0"),
    ("conflict_allowlist", "loom.conflict_allowlist FINAL", "tombstoned_at IS NULL"),
    ("namespace_ontology", "loom.namespace_ontology FINAL", "true"),
    ("ontology_code_refs", "loom.ontology_code_refs FINAL", "tombstoned_at IS NULL"),
    ("profile_schemas", "loom.profile_schemas FINAL", "tombstoned_at IS NULL"),
    ("memory_webhooks", "loom.memory_webhooks FINAL", "is_deleted = 0"),
    ("categories", "loom.categories FINAL", "tombstoned_at IS NULL"),
    (
        "memory_schemas",
        "loom.memory_schemas FINAL",
        "tombstoned_at IS NULL AND status != 'tombstoned'",
    ),
    ("dataset_approvals", "loom.datasets FINAL", "approved_at IS NOT NULL"),
    ("copy_rules", "loom.memory_copy_rules FINAL", "tombstoned_at IS NULL"),
    ("document_rules", "loom.document_rules FINAL", document_rules.SETS_A_RULE),
    ("live_sources", "loom.live_sources FINAL", "deleted = 0"),  # their specs with them
    ("query_history_sources", "loom.query_history_sources FINAL", "tombstoned_at IS NULL"),
    (
        "tracker_sources",  # the org's, counted with its own settings (namespace '')
        "(SELECT org, '' AS namespace, active FROM loom.qa_sources FINAL "
        "WHERE org IN {orgs:Array(String)})",
        "active",
    ),
    # The org's own governance: its model-call switch while off, and its default retention.
    (
        "model_calls_off",
        "(SELECT org, '' AS namespace, enabled FROM loom.org_model_calls FINAL "
        "WHERE org IN {orgs:Array(String)})",
        "enabled = 0",
    ),
    (
        "org_retention",
        "(SELECT org, '' AS namespace, retention_days FROM loom.org_retention FINAL "
        "WHERE org IN {orgs:Array(String)})",
        "retention_days > 0",
    ),
    # The org's outbound screen terms and detector actions, which its admins set again:
    # counted together, as what its outbound screen leaves behind.
    (
        "outbound_screen",
        "(SELECT org, '' AS namespace, removed FROM loom.content_screen_terms FINAL "
        "WHERE org IN {orgs:Array(String)})",
        "removed = 0",
    ),
    # The addresses a user erasure keeps out of the org's directory, hashed under the org's
    # name; the identity source's turns load its other rows again.
    (
        "directory_erasures",
        "(SELECT org, '' AS namespace, state FROM loom.org_identity_people FINAL "
        "WHERE org IN {orgs:Array(String)})",
        f"state = '{org_identity.ERASED}'",
    ),
    # The addresses that were the org's people's, which a mail source's guard refuses,
    # hashed under the org's name: the target's guard reads none of them.
    (
        "address_history",
        "(SELECT DISTINCT org, '' AS namespace, address_sha256 "
        "FROM loom.person_address_history WHERE org IN {orgs:Array(String)})",
        "true",
    ),
    (
        "task_inboxes",  # an inbox is the org's, kept under its owner's namespace
        "(SELECT org, owner_namespace AS namespace, is_deleted FROM loom.task_inboxes FINAL "
        "WHERE org IN {orgs:Array(String)})",
        "is_deleted = 0",
    ),
    ("stewards", _ASSIGNMENTS, _STEWARDS),
    # A composite read's parts read the namespace's sources and live sources, and a person
    # approves each version where it serves: each name with a pending or approved one.
    ("composite_reads", _COMPOSITES, "true"),
    # What protects the namespace's rows: its admins place each hold, and run each speaker
    # erasure, again on the target before anything there deletes or writes what they cover.
    ("legal_holds", "loom.legal_holds FINAL", "state = 'active'"),
    ("speaker_suppressions", "loom.speaker_suppressions FINAL", "state = 'active'"),
)
# Each skill's acts, without text, which `skill_state.fold`, the one reader of an act,
# folds: a skill it answers a revision of is counted.
_SKILL_ACTS = (
    "SELECT org, namespace, name, seq, act, revision, content_sha256 FROM loom.skills "
    f"WHERE {_SCOPE}"
)

# The kinds of `_LEFT_BEHIND` whose live rows are Postgres's under the Postgres authority,
# each with its Postgres table.
_PG_LEFT_BEHIND = {
    "working_memory": "loom.working_memory",
    "tasks": "loom.tasks",
    "conflict_allowlist": "loom.conflict_allowlist",
    "shared": "loom.shared_current",
    "memory_schemas": "loom.record_schemas",
    "suites": "loom.suite_revisions",
    "learnings": "loom.learning_candidates",
    "corrections": "loom.corrections",
    "knowledge_reports": "loom.knowledge_reports",
    "context_offloads": "loom.context_offloads",
    "model_calls_off": "loom.org_model_calls",
    "org_retention": "loom.org_retention",
}
# The `_PG_LEFT_BEHIND` tables of an org's own settings: one row per org, no namespace.
_PG_ORG_OWN = frozenset({"loom.org_model_calls", "loom.org_retention"})
# The live rows of a `_PG_LEFT_BEHIND` table that also keeps rows no longer live.
_PG_LIVE = {
    "loom.shared_current": "row IS NOT NULL AND row->>'tombstoned_at' IS NULL",
    "loom.record_schemas": pg_record_schemas.LIVE,
    "loom.suite_revisions": "NOT EXISTS (SELECT 1 FROM loom.suite_revisions h "
    "WHERE (h.org, h.namespace, h.suite) = (suite_revisions.org, suite_revisions.namespace, "
    "suite_revisions.suite) AND h.revision > suite_revisions.revision)",
    "loom.learning_candidates": "status = 'pending'",
    "loom.corrections": pg_corrections.WAITING,
    "loom.knowledge_reports": f"state IN {_OPEN_REPORTS}",
    "loom.context_offloads": "expires_at > now()",
    "loom.org_model_calls": "NOT enabled",
    "loom.org_retention": "retention_days > 0",
}


async def _left_behind(
    ch: Any, orgs: list[str], only: dict[str, list[str]] | None
) -> dict[str, Any]:
    """What the target rebuilds or its owners redo, named in the manifest for the plan: of
    the whole orgs, or with `--namespace` of the exported namespaces (org → names) only."""
    # An org's own settings (namespace '') reach each of its namespaces.
    keys = [f"{o}/{n}" for o, names in (only or {}).items() for n in [*names, ""]]
    resynced = await _resynced_tags(orgs)
    p = {"orgs": orgs, "keys": keys, "sync": SYNC_WORKER_ACTOR, **resynced}
    scope = "org IN {orgs:Array(String)}" + (
        " AND concat(org, '/', namespace) IN {keys:Array(String)}" if only is not None else ""
    )
    heads = pg.enabled()
    if heads:
        repos = await pg_code_repos.active_entries(orgs, keys if only is not None else None)
        to_register = await pg_sources.to_register(orgs, keys if only is not None else None)
        synced = _PG_RESYNCED
    else:
        repos = await ch.query_all(
            f"SELECT org, namespace, repo, git_remote FROM loom.code_repos FINAL WHERE {scope} "
            "AND active",
            params=p,
        )
        to_register = await ch.query_all(
            "SELECT org, namespace, name, kind FROM loom.knowledge_sources FINAL "
            f"WHERE {scope} AND active AND NOT pending_delete",
            params=p,
        )
        synced = _RESYNCED
    # Under the Postgres authority these kinds are counted in Postgres.
    moved = _PG_LEFT_BEHIND if heads else {}
    legs = " UNION ALL ".join(
        f"SELECT '{kind}' AS kind, org, namespace, count() AS n FROM {table} "
        f"WHERE {scope} AND {live.replace(_RESYNCED, synced)} "
        "GROUP BY org, namespace"
        for kind, table, live in _left_behind_legs(scope, _shadow_scope(only), heads=heads)
        if kind not in moved
    )
    # Only the Postgres authority's join takes settings; ClickHouse-only sends none.
    joined = {"settings": turn_liveness.GONE_JOIN_SETTINGS} if heads else {}
    shadows = [(o, shadow_of(n)) for o, names in (only or {}).items() for n in names]
    # `retention`: the answer labels' live bound, as every read of them binds it.
    retention = settings.answer_feedback_retention_days
    rows = await ch.query_all(
        legs, params={**p, "shadows": shadows, "retention": retention}, **joined
    )
    rows += await _skills(ch, scope, p)
    for kind, table in moved.items():
        counted = await _pg_counts(table, orgs, None if only is None else keys)
        rows += [{"kind": kind, **r} for r in counted]
    # One order for the plan, whichever read gave a row.
    rows.sort(key=lambda r: (r["kind"], r["org"], r["namespace"]))
    return {"code_repos": repos, "knowledge_sources": to_register, "rows": rows}


async def _skills(ch: Any, scope: str, p: dict[str, Any]) -> list[dict[str, Any]]:
    """The skills of each namespace within `scope` that hold a revision, their acts read by
    `_SKILL_ACTS` and folded by `skill_state.fold`, which orders them itself."""
    acts: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for r in await ch.query_all(_SKILL_ACTS.replace(_SCOPE, scope), params=p):
        acts.setdefault((str(r["org"]), str(r["namespace"]), str(r["name"])), []).append(r)
    counted = Counter(
        (org, ns) for (org, ns, _), rows in acts.items() if fold(rows).latest_revision
    )
    return [{"kind": "skills", "org": o, "namespace": n, "n": c} for (o, n), c in counted.items()]


def _shadow_scope(only: dict[str, list[str]] | None) -> str:
    """The derived shadows `_SHADOW_DOCUMENTS` reads: with `--namespace` those of the
    exported namespaces (the `shadows` pairs), else every shadow of the selected orgs."""
    if only is not None:
        return (
            "org IN {orgs:Array(String)} "
            "AND (org, namespace) IN {shadows:Array(Tuple(String, String))}"
        )
    return f"org IN {{orgs:Array(String)}} AND endsWith(namespace, '{SHADOW_SUFFIX}')"


def _left_behind_legs(scope: str, shadows: str, *, heads: bool) -> list[tuple[str, str, str]]:
    """`_LEFT_BEHIND` within `scope`, the derived shadows' documents within `shadows`
    (`_shadow_scope`), where under the Postgres authority (`heads`) the conversations
    leave out the turns the projection tombstoned within it."""
    legs = [
        (k, t.replace(_SCOPE, scope).replace(_SHADOW_SCOPE, shadows), live.replace(_SCOPE, scope))
        for k, t, live in _LEFT_BEHIND
    ]
    if not heads:
        return legs
    gone = turn_liveness.gone_join(scope)
    return [
        (kind, table + gone, turn_liveness.joined_live_sql())
        if kind == "conversations"
        else (kind, table, live)
        for kind, table, live in legs
    ]


async def _pg_counts(table: str, orgs: list[str], keys: list[str] | None) -> list[dict[str, Any]]:
    """The live rows of the Postgres `table` per (org, namespace) of `orgs`, of the
    `org/namespace` pairs `keys` only when given; an org's own row (`_PG_ORG_OWN`) under
    namespace ''."""
    from server.core import pg

    own = table in _PG_ORG_OWN
    ns = "''::text" if own else "namespace"
    args: list[Any] = [[o for o in orgs if not pg.unstorable(o)]]
    where = "org = ANY($1::text[])"
    if table in _PG_LIVE:
        where += f" AND {_PG_LIVE[table]}"
    if keys is not None:
        args.append([k for k in keys if not pg.unstorable(k)])
        where += f" AND org || '/' || {ns} = ANY($2::text[])"
    rows = await pg.fetch(
        f"SELECT org, {ns} AS namespace, count(*) AS n FROM {table} WHERE {where} "
        f"GROUP BY org{'' if own else ', namespace'}",
        *args,
    )
    return [dict(r) for r in rows]


async def export(
    ch: Any, *, orgs: list[str], namespaces: list[str] | None, out: Path
) -> dict[str, Any]:
    """Write the bundle; return its manifest. Every read sees the source's latest writes,
    on whichever replica it lands: an erasure's, and the deletions of one that completed."""
    for org in orgs:  # a bundle naming one is refused by every import
        if reason := org_refusal(org):
            raise TransferRefused(f"{quoted(org)}: {reason}")
    with sequential_reads():
        return await _export(ch, orgs=orgs, namespaces=namespaces, out=out)


async def _export(
    ch: Any, *, orgs: list[str], namespaces: list[str] | None, out: Path
) -> dict[str, Any]:
    from server.core import pg

    erasures = await refuse_unfinished_erasures(ch, orgs)
    source = await _deployment_id(ch)
    p = {"orgs": orgs}
    in_orgs = "WHERE org IN {orgs:Array(String)}"
    if pg.enabled():
        rows = [r async for r in pg_registry.walk(pg_registry.NAMES, "org = ANY($1::text[])", orgs)]
    else:
        rows = [
            r async for r in stream_rows(ch, f"SELECT * FROM loom.namespaces FINAL {in_orgs}", p)
        ]
    if pg.enabled():
        grants = await pg.fetch_rows(
            f"SELECT {', '.join(pg_grants.NAMES)} FROM loom.namespace_grants"
            f" WHERE org = ANY($1::text[]) AND {LIVE_GRANT}",
            orgs,
        )
    else:
        grants = [
            r
            async for r in stream_rows(
                ch,
                f"SELECT * FROM loom.namespace_grants FINAL {in_orgs} AND {LIVE_GRANT}",
                p,
            )
        ]
    selected = select_namespaces(rows, grants, namespaces)
    # An account pulled in for the grants it holds brings its row, not its content.
    content = {
        org: [n for n in names if namespaces is None or n in namespaces]
        for org, names in selected.items()
    }
    found = {n for names in content.values() for n in names}
    missing = sorted(set(orgs) - set(content)) + sorted(set(namespaces or ()) - found)
    if missing:
        raise TransferRefused(f"no memory namespace to export: {', '.join(missing)}")
    await refuse_label_settings(selected, content, rows, grants)
    await refuse_shadow_refusals(ch, content)
    await refuse_unpublished_documents(content)
    await _refuse_owed_deletions(ch, content)
    async with BundleWriter(out) as w:
        rows = [r for r in rows if r["namespace"] in selected.get(r["org"], ())]
        grants = [g for g in grants if g["namespace"] in content.get(g["org"], ())]
        _write(w, "namespaces", rows)
        _write(w, "grants", grants)
        writers = await _identity_sections(w, ch, orgs, selected, content)
        counts: Counts = {}
        users, actors, with_items = await _memories(w, ch, content, counts)
        await _documents(w, ch, content, counts)
        await _deletion_refusals(w, ch, content)
        # No grant of a subject the source revoked lands, and an account it revoked lands with
        # no password (`instance_import._grants`, `_land`).
        keys = _revocation_keys(rows, grants, users, actors | writers)
        _write(w, "revoked", await revocations(ch, keys))
        left = await _left_behind(ch, orgs, None if namespaces is None else content)
        if with_items:
            left["rows"] = sorted(
                [*left["rows"], *with_items], key=lambda r: (r["kind"], r["org"], r["namespace"])
            )
        # After the last read: one requested while the export read may have deleted rows
        # the bundle holds, and a deletion a legal hold kept back meanwhile owes one.
        await refuse_new_erasures(ch, orgs, erasures)
        await _refuse_owed_deletions(ch, content)
        # It hashes every section the export wrote: off the event loop.
        return await in_thread(
            w.finish,
            {
                "source": {
                    "deployment_id": source,
                    "authority": "postgres" if pg.enabled() else "clickhouse",
                    # The type and version the rows were written at, which an import
                    # matches (`deployment_versions`).
                    "shape": shape_of(settings.storage, pg.authority()),
                    "migrations": await _migrations(ch),
                },
                "exported_at": datetime.now(UTC).isoformat(),
                "orgs": orgs,
                "namespaces": selected,
                "content": content,  # the namespaces whose content moves; the rest are rows only
                "counts": counts,
                "left_behind": left,
            },
        )
