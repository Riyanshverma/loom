"""Members of a repository's code namespace write its team rows: file rules and decisions.

A code namespace (a `code-*` entry of the code-repo registry) grants its members
`viewer`: the index is read-only reference data. A repository's shared file rules live
in its primary code namespace, and every member may add them — so a member's
`memory.set` there is admitted although the op needs `writer`, and a member may revise
or delete the memories they wrote there. Nothing else widens: not another person's rows,
not pin / lock / redact, not any `code.*` op, not namespace admin, not any other
namespace kind, not a read. Admins keep their full rights through the ordinary gate,
which runs first. A private repository follows the same rule for its own members: the
member test is a live grant plus the ordinary read gate, which enforces the
restricted-namespace rules. On every repository a scoped or delegated token's claim,
and any token's write claim (`ns_write`), must also reach it, so a join never takes a
token past the claim it was minted with.

`authorize_op` is the transports' gate; `assert_own_row` is the handlers'
second check, once the row is known.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from server.auth.fail_closed import marks_unverified
from server.core.listed_names import quoted_scope
from server.memory.domain.decision_schema import SCHEMA_NAME, is_decision

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

# The ops a code-namespace member may call there at `writer`. memory.set writes a new
# rule (or revises one of the member's own); memory.update / memory.delete by key act on
# the member's own rows only.
CODE_MEMBER_WRITE_OPS: frozenset[str] = frozenset({"memory.set", "memory.update", "memory.delete"})

# True for the current request when the transport admitted it through the
# member rule rather than the ordinary gate: the handler then refuses a row
# another principal wrote.
_member_write: ContextVar[bool] = ContextVar("loom_code_member_write", default=False)


def admitted_as_code_member() -> bool:
    return _member_write.get()


async def is_member(auth: AuthInfo, org: str, namespace: str) -> bool:
    """Whether `auth` is a MEMBER of the code namespace `(org, namespace)`.

    Member = a live grant on the namespace (the subject's own, or a service account's
    creator's — a join writes one; an org-readable read alone is not membership) AND the
    ordinary read gate passes on the namespace itself (a restricted namespace also needs a
    token that names it or the person's own sign-in; a read the branch's trunk admits does
    not count).
    Any other namespace kind or a missing identity is False. No widening for reads:
    `authorize_op` asks it only after the ordinary gate refused one of the member's
    writes, and a member writes only where the token's own write ceiling
    (`delegation.write_ceiling`) reaches too."""
    from server.auth.authz import _is_code_namespace, _lookup_grant, check_authorized
    from server.core.errors import IdentityIncompleteError
    from server.operations.base import Role

    if not _is_code_namespace(org, namespace):
        return False
    if not auth.subject or await _lookup_grant(org, namespace, auth.subject) is None:
        return False
    try:
        # The read is the member's own: a platform admin's repository read is not
        # membership, nor is a read of the trunk whose readers read this branch.
        await check_authorized(
            auth,
            Role.VIEWER,
            org=org,
            namespace=namespace,
            allow_repository_read=False,
            allow_trunk_read=False,
        )
    except (PermissionError, IdentityIncompleteError):
        return False
    return True


@marks_unverified
async def authorize_op(
    auth: AuthInfo | None, op: Any, *, org: str | None, namespace: str | None, **flags: Any
) -> None:
    """The transports' authorization: the ordinary gate at the op's role. When it
    refuses, the agent that owns the namespace is admitted to an owner's op
    (`agents.owns`), the owner a first write named to a read of the row it may
    complete (`namespace.owner_reads`: `namespace.get`), or the member rule admits the
    call and the request is marked so its handler refuses another principal's row. None of
    them admits a namespace the gate's label step hides (`namespace_labels.filter_reach`),
    whichever check refused first.
    A read-only bot's token (`bot_flags`) is never admitted as a member's, so it writes no
    team rule. A member whose token's claim leaves the repository out gets
    `_claim_refusal`, whatever their grant: the claim is what refuses them, where the
    ordinary refusal offers a grant or a token minted at the op's role."""
    from server.auth import agents
    from server.auth.authz import check_authorized
    from server.auth.delegation import write_ceiling
    from server.auth.namespace_labels import filter_reach

    _member_write.set(False)
    name = str(getattr(op, "name", ""))
    read_only = auth is not None and auth.bot_flags.read_only
    member_op = name in CODE_MEMBER_WRITE_OPS and not read_only
    try:
        await check_authorized(
            auth,
            op.required_role,
            org=org,
            namespace=namespace,
            member_write=member_op,
            **flags,
        )
    except PermissionError:
        from server.identity.app.namespace import owner_reads

        # The caller's own check can refuse before the label step runs, and the owner's
        # fallback checks the org alone: a namespace the label step refuses stays refused.
        await filter_reach(auth, org, namespace, op.required_role)
        if await agents.owns(auth, name, org, namespace):
            return
        if await owner_reads(auth, name, org, namespace):
            return
        if auth is None or not org or not namespace or not member_op:
            raise
        if not await is_member(auth, org, namespace):
            raise
        if write_ceiling(auth, org, namespace) is None:
            raise PermissionError(_claim_refusal(name, quoted_scope(org, namespace))) from None
        _member_write.set(True)


def _claim_refusal(op_name: str, where: str) -> str:
    return (
        f"{op_name} on {where}: this token acts for a member of this repository, but its "
        "claim does not reach it. A token whose namespaces name the repository (and whose "
        "write claim, if it has one, holds it) writes a member's own team rows there."
    )


def _author(actor: str) -> str:
    for prefix in ("human:", "process:"):
        if actor.startswith(prefix):
            return actor[len(prefix) :]
    return actor


def refusal_hint(existing: Any, *, op: str) -> dict[str, Any]:
    """The structured `hint` a refused member write carries (the refusal says how to
    make it right), so any client can show who wrote the row and what a member can do
    instead. `kind` follows the pre-edit block (a row typed or tagged `decision` is a
    decision); only a typed decision changes the steps, since a newer rule supersedes a
    tagged one."""
    key = str(getattr(existing, "memory_key", "") or "")
    ns = str(getattr(existing, "namespace", "") or "")
    author = _author(str(getattr(existing, "actor", "") or "")) or "another member"
    memory_type = str(getattr(existing, "memory_type", "") or "")
    typed_decision = memory_type == SCHEMA_NAME
    decision = is_decision(memory_type, getattr(existing, "tags", None) or [])
    if typed_decision:
        # A member cannot call decision.record, and no rule is shown above a typed decision.
        # memory.update would not change the decision's record; decision.record does.
        steps = [
            f"ask {author} (who can memory.delete {key!r}) or a maintainer of {ns!r} (who "
            "can record the corrected decision with decision.record and delete this one)"
        ]
    else:
        steps = [
            f"write a corrected rule for the same file with memory.set in {ns!r} (a new key, "
            "files set, tag constraint): it is shown above this one for everyone",
            f"tell {author} or a maintainer of {ns!r}: they can memory.delete {key!r}",
        ]
    return {
        "code": "TEAM_RULE_NOT_YOURS",
        "kind": "decision" if decision else "rule",
        "author": author,
        "memory_key": key,
        "namespace": ns,
        "next": steps,
    }


def _written_by_caller(row: Any) -> bool:
    """Whether the server-stamped `actor` of `row` is the caller's."""
    from server.memory.app.provenance import writer_actor

    mine = writer_actor()
    return bool(mine) and str(getattr(row, "actor", "") or "") == mine


def assert_own_row(existing: Any, *, op: str) -> None:
    """The second check: under the member rule, a row written by another principal (its
    server-stamped `actor`) is refused 403 — a member revises and deletes only their own
    rows — with a `hint` naming the author, the key and what the member can do instead.
    A no-op for a call the ordinary gate admitted (a maintainer), or when there is no row."""
    if existing is None or not _member_write.get() or _written_by_caller(existing):
        return
    from fastapi import HTTPException

    hint = refusal_hint(existing, op=op)
    raise HTTPException(
        status_code=403,
        detail={
            "code": "AUTH_INSUFFICIENT",
            "message": (
                f"{op}: the team {hint['kind']} {hint['memory_key']!r} "
                f"was written by {hint['author']}; "
                "a member of this code namespace may change only the rows they wrote. "
                f"Instead: {'; or '.join(hint['next'])}."
            ),
            "hint": hint,
        },
    )
