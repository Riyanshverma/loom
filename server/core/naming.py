"""Shared namespace-name validation, and `named()`: how an identity filter reads
the "-" sentinel the SDKs stamp.

One rule set for every place that accepts a namespace name — the
`LOOM_DEFAULT_NAMESPACE` setting, a registry row for a new name
(`namespace_autoregister.refuse_new_name`), and the SPA's create dialog — so
they cannot drift apart. A name of another alphabet that already holds rows stays
readable, writable and erasable. Of the rule, every call that names a namespace
keeps the length, for a new name and for one in use, before anything is read
of it (`sent_name_refusal`, which bounds an org too).

The shape: 1–128 chars of lowercase `[a-z0-9-]`, starting with a letter
or digit (a trailing hyphen is legal). Callers with *extra* rules (e.g.
the settings validator reserving `personal-*` for per-subject
auto-provisioning) layer them on top. Four forms are each kept for one writer
here: single sign-on's `u-…` names where it creates them, a mirror's `acl-` and
24 hex digits, a code store's `crs-` and 24 hex digits, and a derived shadow's
`<namespace>~derived`.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterable
from typing import Any, Literal

NAMESPACE_MAX_LEN = 128


def sent_name_refusal(kind: Literal["org", "namespace"], value: str) -> str:
    """Why a call may not send `value` as an org or as a namespace ('' when it fits): a
    namespace name is at most `NAMESPACE_MAX_LEN` characters and an org name at most
    `cell.ORG_MAX_BYTES` UTF-8 bytes, each measured as sent. It judges no alphabet, names
    two sizes and nothing of the value, and never raises: a lone surrogate counts the
    bytes of its code point."""
    if kind == "org":
        from server.core.cell import ORG_MAX_BYTES, org_size_refusal

        # A character is four bytes at most, so a name this short is not encoded.
        if len(value) * 4 <= ORG_MAX_BYTES:
            return ""
        return org_size_refusal(len(value.encode(errors="surrogatepass")))
    if len(value) <= NAMESPACE_MAX_LEN:
        return ""
    return f"namespace name is {len(value)} characters; the maximum is {NAMESPACE_MAX_LEN}"


# The value of an absent optional identity field (user_id, session_id, run_id)
# on the wire and in every row.
SENTINEL = "-"
# The values that name no user, session or run. The spend rollup's view
# (170_agent_spend_hourly.sql) lists the same two, so a ledger row it counts
# for no user is one `named` reads as no user.
ANONYMOUS_IDS = ("", SENTINEL)
# An id a caller declares for its own bookkeeping (a prompt, a tool call, a conversation, a
# benchmark run): opaque, grants nothing, and dropped when malformed, never refused.
DECLARED_ID = re.compile(r"[a-zA-Z0-9_.:-]{1,128}")


def declared_id(value: Any) -> str:
    """`value` when it is a well-formed declared id, else ''."""
    return value if isinstance(value, str) and DECLARED_ID.fullmatch(value) else ""


# Namespaces single sign-on creates on a first sign-in (`u-<name>-<hash>`).
# Their names follow from the email, so where it creates them nobody else
# may: it would be waiting, with its creator's grants, for that person's
# first sign-in.
SSO_NAMESPACE_PREFIX = "u-"


# The names JIT tries (server/auth/jit.py): `u-`, the email's local part (up
# to 40), 8 hex of its hash, then maybe `-2` to `-6` or 8 more random hex.
_SSO_NAMESPACE_RE = re.compile(
    rf"{SSO_NAMESPACE_PREFIX}.{{1,40}}-[0-9a-f]{{8}}(-[2-6]|-[0-9a-f]{{8}})?"
)


def is_sso_namespace_name(namespace: str) -> bool:
    """Whether `namespace` has the form of a name JIT gives a person."""
    return bool(_SSO_NAMESPACE_RE.fullmatch(namespace))


def reserved_for_sso(namespace: str) -> bool:
    """Whether a new namespace by this name is single sign-on's to create."""
    from server.settings import settings

    return settings.oidc_jit_provision and is_sso_namespace_name(namespace)


# A namespace's mirror: where its mirrored sources' documents live, each shown only to
# a reader its store's permission list admits (docs/architecture/document-sources.md).
# No token is admitted to a name of this form, and no org-wide scope reaches one.
MIRROR_PREFIX = "acl-"
_MIRROR_FORM = MIRROR_PREFIX + "[0-9a-f]{24}"
_MIRROR_NAME = re.compile(_MIRROR_FORM)
MIRROR_REFUSED = "names of the form acl-<24 hex> are reserved for mirrors"


def new_mirror_name() -> str:
    """A fresh mirror name, of the form `is_mirror_name` reads."""
    return MIRROR_PREFIX + secrets.token_hex(12)


def is_mirror_name(namespace: str) -> bool:
    """Whether `namespace` has a mirror's name, which the gate admits no token to."""
    return _MIRROR_NAME.fullmatch(namespace) is not None


def mirror_name_sql(column: str = "namespace") -> str:
    """`is_mirror_name` over `column`, as a ClickHouse term."""
    return f"match({column}, '^{_MIRROR_FORM}$')"


# A code store holds the chunks that several branches of one repository share
# (docs/architecture/code-index-architecture.md). Like a mirror it is internal: no token is
# admitted to a name of this form and no org-wide scope reaches one. Both forms are
# refused at the same places, and they are read through the helpers below, so a reader
# that must leave out what no caller may name calls one function. (Not to be confused with
# `reserved_for_sso`, which keeps a different prefix for the accounts single sign-on makes.)
_STORE_FORM = "crs-[0-9a-f]{24}"
_STORE_NAME = re.compile(_STORE_FORM)
# A namespace's derived shadow, `<namespace>~derived`, holds the rows written from reads of
# other namespaces, each served only to a reader of all of them (docs/architecture/labels.md).
# It is internal as a mirror is. A new name never holds `~`, but an older one may, so every
# name `shadow_of` returns is of the form, whatever its target holds. `.` matches a line
# break in ClickHouse's `match` and in Postgres, and with DOTALL here.
SHADOW_SUFFIX = "~derived"
_SHADOW_FORM = ".+~derived"
_SHADOW_NAME = re.compile(_SHADOW_FORM, re.DOTALL)
_RESERVED_FORM = f"((acl|crs)-[0-9a-f]{{24}}|{_SHADOW_FORM})"
_RESERVED_NAME = re.compile(_RESERVED_FORM, re.DOTALL)
# `is_reserved_name` as one pattern over the whole name, for a statement that binds it.
RESERVED_NAME_PATTERN = f"^{_RESERVED_FORM}$"
STORE_REFUSED = "names of the form crs-<24 hex> are reserved for code stores"
SHADOW_REFUSED = "names of the form <namespace>~derived are reserved for derived rows"
RESERVED_REFUSED = (
    "names of the form acl-<24 hex>, crs-<24 hex> and <namespace>~derived are reserved "
    "for mirrors, code stores and derived rows"
)
# A token's `*` claim reaches every namespace; no write, registration or saved default
# names a namespace `*`.
WILDCARD_REFUSED = (
    "`*` names every namespace a token reaches, not one namespace: name the namespace to write to"
)


def is_store_name(namespace: str) -> bool:
    """Whether `namespace` has a code store's name."""
    return _STORE_NAME.fullmatch(namespace) is not None


def store_name_sql(column: str = "namespace") -> str:
    """`is_store_name` over `column`, as a ClickHouse term."""
    return f"match({column}, '^{_STORE_FORM}$')"


def shadow_of(namespace: str) -> str:
    """The derived shadow of `namespace`. Never validated as a name a caller may send."""
    return namespace + SHADOW_SUFFIX


def is_shadow(namespace: str) -> bool:
    """Whether `namespace` is a derived shadow: a target's name with `SHADOW_SUFFIX`."""
    return _SHADOW_NAME.fullmatch(namespace) is not None


def target_of(namespace: str) -> str:
    """The namespace a shadow derives from; any other name is its own target."""
    return namespace[: -len(SHADOW_SUFFIX)] if is_shadow(namespace) else namespace


def shadow_name_sql(column: str = "namespace") -> str:
    """`is_shadow` over `column`, as a ClickHouse term."""
    return f"match({column}, '^{_SHADOW_FORM}$')"


def key_names(namespace: str) -> list[str]:
    """The names one key, record key, memory id or document address is held under:
    `namespace`'s target, then the target's derived shadow."""
    target = target_of(namespace)
    return [target, shadow_of(target)]


def shadow_targets(names: Iterable[str]) -> dict[str, str]:
    """The target of each derived shadow among `names`, by its name."""
    return {ns: target_of(ns) for ns in names if is_shadow(ns)}


def is_reserved_name(namespace: str) -> bool:
    """Whether `namespace` has a mirror's, a code store's or a derived shadow's name: a name
    the gate admits no token to, and no org-wide read or export shows."""
    return _RESERVED_NAME.fullmatch(namespace) is not None


def reserved_name_sql(column: str = "namespace") -> str:
    """`is_reserved_name` over `column`, as a ClickHouse term."""
    return f"match({column}, '{RESERVED_NAME_PATTERN}')"


def not_reserved_sql(column: str = "namespace") -> str:
    """A WHERE term that leaves mirrors, code stores and derived shadows out of a read over
    `column`."""
    return f"NOT {reserved_name_sql(column)}"


# `not_reserved_sql` over `namespace`, in Postgres's regex operator.
NOT_RESERVED_PG = f"namespace !~ '{RESERVED_NAME_PATTERN}'"


def named(value: str | None, *, wildcard: bool = False) -> str | None:
    """An identity filter's value, or None when it names nothing: empty, or the
    SENTINEL the SDKs stamp on every call that names no user, session or run.
    With `wildcard`, "*" (every agent / session) names nothing too."""
    if value is None or value in ANONYMOUS_IDS or (wildcard and value == "*"):
        return None
    return value


def org_or_sentinel(org: str) -> str:
    """SENTINEL for an org that names none ("", "-" or "*"), so no org's erasure matches it."""
    return named(org, wildcard=True) or SENTINEL


def is_anonymous_user(user_id: str) -> bool:
    """Whether `user_id` names no user: the sentinel, or the empty string a stored row
    may carry."""
    return named(user_id) is None


def session_spellings(session_id: str) -> list[str]:
    """The stored session ids that mean `session_id`: no session is '-', or the empty
    string a stored row may carry, so either spelling is the other."""
    return [SENTINEL, ""] if named(session_id) is None else [session_id]


def same_session(a: str, b: str) -> bool:
    """Whether two stored session ids are one session ('-' and "" are both none)."""
    return b in session_spellings(a)


def present(value: Any) -> str | None:
    """An identity field as the gates read it: None when missing, blank or the
    "-" sentinel, else the value stripped."""
    return named(str(value or "").strip())


def names_session(session_id: str) -> bool:
    """Whether a session id names a session rather than "not given"."""
    return named(session_id.strip()) is not None


# The most namespaces one token mint names.
# not a setting: a wire maximum, which the token guide and the HTTP reference state
MINT_NAMESPACES_MAX = 500
# What every mint path answers for an entry that names no namespace. It repeats no entry.
NO_NAMESPACE_NAMED = (
    'a namespace entry is a name as written: not empty, not blank, not "-", '
    "and with no white space around it"
)


def names_no_namespace(entry: str) -> bool:
    """Whether a token mint's entry names no namespace as written: it is empty, blank
    or the "-" sentinel, or has white space around its name. A mint refuses such an
    entry; it neither trims it nor leaves it out."""
    return present(entry) != entry


_NAMESPACE_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
# Why a registry row is refused for a new name of another alphabet (`fits_rule`).
NEW_NAME_REFUSED = (
    "a new namespace takes a name of lowercase letters, digits and hyphens, starting with "
    "a letter or digit (e.g. team-alpha): name an existing namespace or one of that form"
)


def fits_rule(name: str) -> bool:
    """Whether `name`, as given, is of the rule's alphabet: lowercase letters, digits and
    hyphens, starting with a letter or digit. Its length is judged apart
    (`NAMESPACE_MAX_LEN`)."""
    return _NAMESPACE_RE.fullmatch(name) is not None


def fits_namespace(name: str) -> bool:
    """Whether `name` is in the shape the server gives a namespace: of the rule's
    alphabet (`fits_rule`) and no longer than `NAMESPACE_MAX_LEN`."""
    return fits_rule(name) and len(name) <= NAMESPACE_MAX_LEN


def validate_namespace_name(value: str) -> str:
    """Return the stripped name, or raise ``ValueError`` describing why it
    can't be used as a namespace."""
    v = (value or "").strip()
    if not v:
        raise ValueError("namespace name is empty")
    if reason := sent_name_refusal("namespace", v):
        raise ValueError(reason)
    if not _NAMESPACE_RE.fullmatch(v):
        raise ValueError(
            f"{v!r} is not a valid namespace name. Use lowercase letters, "
            "digits and hyphens, starting with a letter or digit "
            "(e.g. 'team-alpha')."
        )
    return v


def slugify(text: str, *, max_len: int) -> str:
    """Lowercase ASCII letters and digits, every other run collapsed to one
    hyphen, trimmed of hyphens, cut to `max_len`: "Custom Chat (loom bridge)"
    → "custom-chat-loom-bridge". A bare slug; callers add their prefix and
    their fallback for an empty result."""
    cleaned: list[str] = []
    prev_hyphen = False
    for ch in text.lower():
        if "a" <= ch <= "z" or "0" <= ch <= "9":
            cleaned.append(ch)
            prev_hyphen = False
        elif not prev_hyphen:
            cleaned.append("-")
            prev_hyphen = True
    return "".join(cleaned).strip("-")[:max_len]
