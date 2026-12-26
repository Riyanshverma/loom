"""Code refs resolved against fake index reads (`server/identity/app/code_refs.py`): each
refusal's message and detail, the namespace's repository as the default, a repository
the caller cannot read answered as an unknown one, a bare owner/name two configured
repositories share, a stored ref kept without an index read, refs resolved one at a
time over the namespace's repositories read once, and the id forms of refs only compared,
with no index read and each repository looked up once."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import memory_links
from server.code.app.repo_scope import Repository
from server.code.domain.anchor import Definition
from server.code.domain.index.remote import entry_tag
from server.code.domain.index.repos import RegistryUnread
from server.core.errors import ValidationError
from server.core.listed_names import quoted_name
from server.identity.app import code_refs
from server.identity.store import ontology as ontology_store
from server.knowledge.app import document_rules
from server.observability.event_args import bounded_error

REMOTES = ("https://github.com/acme/billing", "https://git.example.com/acme/billing")


def _id(remote: str) -> str:
    return entry_tag(remote, "").removeprefix("repo:")


BILLING = Repository(_id(REMOTES[0]), "acme/billing", "code-billing")
FORK = Repository(_id(REMOTES[1]), "acme/billing", "code-billing-fork")
WEB = Repository(_id("https://github.com/acme/web"), "acme/web", "code-web")
B = BILLING.repo_id
HEAD = "3f2a9c1e0b7d" + "0" * 28


class World:
    """The registry, the caller's grants and the index the resolver reads."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.repos = {r.repo_id: r for r in (BILLING, WEB)}
        self.readable = {BILLING.repo_id, WEB.repo_id}
        self.namespace_repo = BILLING.repo_id
        self.document_repo = ""
        # The stored refs of the namespace's entries that are not retired.
        self.live_refs: list[str] = []
        self.heads = {BILLING.code_namespace: HEAD, FORK.code_namespace: HEAD}
        self.paths = {"models/customer.py", "models/empty.py"}
        self.defs: list[tuple[Definition, str]] = [
            (Definition("models/customer.py", "Customer", "Customer", kind="class"), "class C"),
            (Definition("models/customer.py", "Customer.save", "save", kind="method"), "def s"),
            (Definition("models/customer.py", "Account.save", "save", kind="method"), "def a"),
        ]
        self.reads: list[str] = []
        monkeypatch.setattr(code_refs, "repositories_by_id", self._by_id)
        monkeypatch.setattr(code_refs, "readable_repository", self._readable_repository)
        monkeypatch.setattr(code_refs, "namespace_repo_tag", self._tag)
        monkeypatch.setattr(code_refs, "configured_repos", self._configured)
        monkeypatch.setattr(document_rules, "anchor_rules_of", self._rules)
        monkeypatch.setattr(ontology_store, "read_live_code_refs", self._live_refs)
        monkeypatch.setattr(memory_links, "indexed_head", self._head)
        monkeypatch.setattr(memory_links, "present_paths", self._present)
        monkeypatch.setattr(memory_links, "indexed_file_definitions", self._definitions)
        monkeypatch.setattr(memory_links, "names_in_file", self._names)

    def _by_id(self, _org: str) -> dict[str, Repository]:
        return dict(self.repos)

    async def _readable_repository(self, _org: str, *, repo: str, namespace: str) -> Any:
        rid = repo.removeprefix("repo:")
        found = self.repos.get(rid) or next(
            (r for r in self.repos.values() if repo in (r.name, r.code_namespace)), None
        )
        if found is None or found.repo_id not in self.readable:
            return None
        return SimpleNamespace(repository=found)

    def _tag(self, _org: str, _ns: str) -> str:
        return f"repo:{self.namespace_repo}" if self.namespace_repo else ""

    def _configured(self) -> list[Any]:
        return [SimpleNamespace(org="acme", git_remote=remote, repo="") for remote in REMOTES]

    async def _rules(self, _org: str, _ns: str) -> Any:
        return SimpleNamespace(document_repo=self.document_repo)

    async def _live_refs(self, _org: str, _ns: str) -> list[str]:
        return list(self.live_refs)

    async def _head(self, _org: str, ns: str) -> str:
        self.reads.append("head")
        return self.heads.get(ns, "")

    async def _present(self, _org: str, _ns: str, paths: list[str]) -> set[str]:
        return {p for p in paths if p in self.paths}

    async def _definitions(
        self, _org: str, _ns: str, path: str, *, names: list[str], qualified_names: list[str]
    ) -> list[tuple[Definition, str]]:
        self.reads.append("definitions")
        return [(d, s) for d, s in self.defs if d.path == path and d.name in names]

    async def _names(self, _org: str, _ns: str, path: str, *, limit: int) -> list[str]:
        self.reads.append("names")
        return ["Customer", "Customers", "Account", "save", "load", "close"][:limit]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


async def _resolve(*texts: str, stored: dict[str, str] | None = None) -> list[Any]:
    return await code_refs.resolve_refs("acme", "billing", list(texts), stored=stored or {})


async def _refused(*texts: str) -> ValidationError:
    with pytest.raises(ValidationError) as refused:
        await _resolve(*texts)
    return refused.value


async def test_a_ref_resolves_with_its_signature(world: World) -> None:
    [ref] = await _resolve("acme/billing:models/customer.py#Customer")
    assert (ref.stored, ref.shown) == (
        f"{B}:models/customer.py#Customer",
        "acme/billing:models/customer.py#Customer",
    )
    assert (ref.code_namespace, ref.qualified_name, ref.symbol_kind) == (
        "code-billing",
        "Customer",
        "class",
    )
    assert (ref.def_kind, ref.head, ref.signature, ref.kept) == (
        "container",
        HEAD,
        "class C",
        False,
    )
    [file_ref] = await _resolve("models/customer.py")
    assert (file_ref.stored, file_ref.def_kind) == (f"{B}:models/customer.py", "file")


async def test_the_namespace_repository_is_the_default_and_a_repeat_is_kept_once(
    world: World,
) -> None:
    refs = await _resolve(
        "models/customer.py#Customer.save", f"repo:{B}:models/customer.py#Customer.save"
    )
    assert [r.stored for r in refs] == [f"{B}:models/customer.py#Customer.save"]
    assert refs[0].symbol_kind == "method" and refs[0].def_kind == "leaf"


async def test_refs_resolved_one_at_a_time_read_the_namespace_s_repositories_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `ref_defaults` reads the namespace's repositories for refs that each name
    their own, or when `resolve_ref` answers a ref otherwise than `resolve_refs` does."""
    read: list[str] = []
    rules = document_rules.anchor_rules_of

    async def counted(org: str, ns: str) -> Any:
        read.append(ns)
        return await rules(org, ns)

    monkeypatch.setattr(document_rules, "anchor_rules_of", counted)
    assert await code_refs.ref_defaults("acme", "billing", ["acme/billing:models/a.py"]) == []
    assert read == []
    texts = ["models/customer.py#Customer", "acme/billing:models/empty.py"]
    defaults = await code_refs.ref_defaults("acme", "billing", texts)
    assert (defaults, read) == ([BILLING], ["billing"])
    one_at_a_time = [await code_refs.resolve_ref("acme", t, defaults) for t in texts]
    assert read == ["billing"]
    assert one_at_a_time == await _resolve(*texts)
    with pytest.raises(ValidationError) as refused:
        await code_refs.resolve_ref("acme", "models/gone.py", defaults)
    assert (refused.value.extra["reason"], refused.value.extra["index"]) == ("ref_path_missing", 1)


async def test_stored_forms_read_no_index_and_look_each_repository_up_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a ref only compared with stored refs reads the index, so one whose code
    is gone gets no id form, when a repository written twice is looked up twice, or when
    a ref that does not parse or names a repository the caller cannot read gets one."""
    world.paths.clear()  # the code is gone: a resolution would refuse every ref
    world.readable.discard(WEB.repo_id)
    looked: list[str] = []
    repository_of = code_refs.repository_of

    async def counted(org: str, repo: str, refused: Any, defaults: Any) -> Any:
        looked.append(repo)
        return await repository_of(org, repo, refused, defaults)

    monkeypatch.setattr(code_refs, "repository_of", counted)
    texts = [
        "models/customer.py#Customer",
        "acme/billing:models/a.py",
        "acme/billing:models/b.py#B",
        "acme/web:x.py",
        "a.py#X#Y",
    ]
    defaults = await code_refs.ref_defaults("acme", "billing", texts)
    assert await code_refs.stored_forms("acme", [*texts, texts[0]], defaults) == {
        "models/customer.py#Customer": f"{B}:models/customer.py#Customer",
        "acme/billing:models/a.py": f"{B}:models/a.py",
        "acme/billing:models/b.py#B": f"{B}:models/b.py#B",
        "acme/web:x.py": "",
        "a.py#X#Y": "",
    }
    assert world.reads == []
    assert looked == ["", "acme/billing", "acme/web"]


async def test_a_stored_ref_that_is_not_missing_is_kept_without_an_index_read(
    world: World,
) -> None:
    world.paths.clear()  # its code moved: a fresh resolution would refuse it
    stored = f"{B}:models/customer.py#Customer"
    [ref] = await _resolve("acme/billing:models/customer.py#Customer", stored={stored: "current"})
    assert (ref.stored, ref.kept, world.reads) == (stored, True, [])
    error = await _refused("acme/billing:models/customer.py#Customer")
    assert error.extra["reason"] == "ref_path_missing"


@pytest.mark.parametrize(
    ("text", "sub", "message"),
    [
        (
            " ",
            "empty",
            "Not registered: code ref 1 is empty; write <repo>:<path>#<Symbol>, or remove it.",
        ),
        (
            "acme/billing:",
            "no_path",
            "Not registered: code ref 1 'acme/billing:' names no file; write "
            "<repo>:<path>#<Symbol>.",
        ),
        (
            "acme/billing:a:b.py",
            "colon_in_path",
            "Not registered: code ref 1 'acme/billing:a:b.py': a path cannot hold ':'; write "
            "<repo>:<path>#<Symbol>, with ':' only after the repository.",
        ),
        (
            "a.py#X#Y",
            "hash_in_symbol",
            "Not registered: code ref 1 'a.py#X#Y': a symbol cannot hold '#'; write one '#', "
            "before the symbol.",
        ),
        (
            "acme/billing:../x.py",
            "path_escape",
            "Not registered: code ref 1 'acme/billing:../x.py': the path leaves the repository; "
            "write it from the repository root, without '..' or a leading '/'.",
        ),
    ],
)
async def test_a_ref_that_does_not_parse_is_refused_with_its_sub_reason(
    world: World, text: str, sub: str, message: str
) -> None:
    error = await _refused(text)
    assert error.message == message
    assert error.extra == {"reason": "ref_syntax", "index": 1, "text": text, "detail": sub}


async def test_the_first_refusal_by_position_is_raised(world: World) -> None:
    error = await _refused("models/customer.py", "acme/billing:gone.py", "a.py#X#Y")
    assert (error.extra["reason"], error.extra["index"]) == ("ref_path_missing", 2)


async def test_an_index_refusal_names_the_ref_the_reason_and_the_remedy(world: World) -> None:
    error = await _refused("acme/billing:gone.py#X")
    assert error.message == (
        "Not registered: code ref 1 'acme/billing:gone.py#X': 'gone.py' is not in "
        "'acme/billing' at 3f2a9c1e0b7d; write the path from the repository root."
    )
    assert error.extra == {
        "reason": "ref_path_missing",
        "index": 1,
        "text": "acme/billing:gone.py#X",
        "path": "gone.py",
        "symbol": "X",
        "repo": "acme/billing",
        "head": "3f2a9c1e0b7d",
    }
    world.heads.clear()
    error = await _refused("acme/billing:models/customer.py")
    assert error.message == (
        "Not registered: code ref 1 'acme/billing:models/customer.py': 'acme/billing' is "
        "configured but not indexed yet; it can be referenced once its first index finishes "
        "(`loom code backfill` starts one)."
    )
    assert error.extra["reason"] == "ref_not_indexed" and error.extra["repo"] == "acme/billing"


async def test_a_symbol_not_found_lists_the_closest_names_read_only_then(world: World) -> None:
    error = await _refused("acme/billing:models/customer.py#Custmer")
    assert error.message == (
        "Not registered: code ref 1 'acme/billing:models/customer.py#Custmer': no 'Custmer' in "
        "'models/customer.py'; it defines Customer, Customers, save, close, Account."
    )
    assert error.extra["names"] == ["Customer", "Customers", "save", "close", "Account"]
    assert world.reads.count("names") == 1
    world.reads.clear()
    await _resolve("acme/billing:models/customer.py#Customer")
    assert "names" not in world.reads


async def test_a_file_the_index_holds_no_symbol_of_says_to_refer_to_the_file(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none(*_args: Any, **_kw: Any) -> list[str]:
        return []

    monkeypatch.setattr(memory_links, "names_in_file", none)
    error = await _refused("acme/billing:models/empty.py#X")
    assert error.message == (
        "Not registered: code ref 1 'acme/billing:models/empty.py#X': no 'X' in "
        "'models/empty.py'; "
        "the index holds no symbol in it; refer to the file alone as "
        "'acme/billing:models/empty.py'."
    )


async def test_a_bare_name_of_several_symbols_asks_for_the_qualified_name(world: World) -> None:
    error = await _refused("acme/billing:models/customer.py#save")
    assert error.message == (
        "Not registered: code ref 1 'acme/billing:models/customer.py#save': 'save' names 2 "
        "symbols in 'models/customer.py' (Customer.save, Account.save); write the qualified name."
    )
    assert error.extra["names"] == ["Customer.save", "Account.save"]


@pytest.mark.parametrize("case", ["none", "several", "one unreadable"])
async def test_a_ref_without_a_repository_reads_the_same_whatever_the_caller_cannot_see(
    world: World, case: str
) -> None:
    world.namespace_repo = "" if case == "none" else BILLING.repo_id
    if case == "several":  # the namespace's own, unreadable, and its documents' repository
        world.readable, world.document_repo = {WEB.repo_id}, WEB.repo_id
    if case == "one unreadable":
        world.readable = set()
    error = await _refused("models/customer.py")
    listed = "; repositories you can read here: 'acme/web'" if case == "several" else ""
    assert error.message == (
        "Not registered: code ref 1 'models/customer.py' names no repository; write it as "
        f"'<owner/name>:models/customer.py'{listed}."
    )
    assert error.extra["readable"] == (["acme/web"] if case == "several" else [])


async def test_a_stored_ref_adds_its_repository_to_the_namespaces(world: World) -> None:
    world.live_refs = [f"{WEB.repo_id}:app.py", f"{B}:models/customer.py"]
    error = await _refused("models/customer.py")
    assert error.extra["readable"] == ["acme/billing", "acme/web"]
    # The namespace's own repository alone, the stored ref one of its files.
    world.live_refs = [f"{B}:models/customer.py"]
    [ref] = await _resolve("models/customer.py")
    assert ref.repo_id == B


async def test_an_unread_registry_answers_as_a_namespace_without_repositories(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unread(_org: str) -> dict[str, Repository]:
        raise RegistryUnread("down")

    monkeypatch.setattr(code_refs, "repositories_by_id", unread)
    error = await _refused("models/customer.py")
    assert error.extra["reason"] == "ref_repository_required"


async def test_an_unreadable_repository_answers_as_an_unknown_one(world: World) -> None:
    world.readable.discard(WEB.repo_id)
    hidden = await _refused("acme/web:x.py")
    unknown = await _refused("acme/nothing:x.py")
    assert hidden.message.replace("acme/web", "R") == unknown.message.replace("acme/nothing", "R")
    assert hidden.message == (
        "Not registered: code ref 1 'acme/web:x.py': no repository 'acme/web' that you can "
        "read; "
        "add it with code.repo.add (Add repository on the Repositories page), or ask an admin "
        "of its code namespace for viewer."
    )
    assert (
        set(hidden.extra)
        == set(unknown.extra)
        == {
            "reason",
            "index",
            "text",
            "path",
            "repo",
        }
    )


async def test_a_bare_owner_name_two_repositories_share(world: World) -> None:
    world.repos[FORK.repo_id] = FORK
    world.readable = {BILLING.repo_id, FORK.repo_id}
    error = await _refused("acme/billing:models/customer.py")
    assert error.message == (
        "Not registered: code ref 1 'acme/billing:models/customer.py': 'acme/billing' names 2 "
        f"repositories you can read; write one by id: repo:{B} (github.com/acme/billing), "
        f"repo:{FORK.repo_id} (git.example.com/acme/billing)."
    )
    assert error.extra["candidates"] == [
        {"id": f"repo:{B}", "remote": "github.com/acme/billing"},
        {"id": f"repo:{FORK.repo_id}", "remote": "git.example.com/acme/billing"},
    ]
    # An id form names the exact one.
    [ref] = await _resolve(f"repo:{FORK.repo_id}:models/customer.py")
    assert ref.stored == f"{FORK.repo_id}:models/customer.py"
    # The one the caller reads is taken, and none read is an unknown repository.
    world.readable = {FORK.repo_id}
    [ref] = await _resolve("acme/billing:models/customer.py")
    assert ref.repo_id == FORK.repo_id
    world.readable = set()
    error = await _refused("acme/billing:models/customer.py")
    assert error.extra["reason"] == "ref_repository_unknown"


async def test_readable_repo_ids_fails_closed(world: World) -> None:
    world.readable = {BILLING.repo_id}
    ids = await code_refs.readable_repo_ids("acme", [BILLING.repo_id, WEB.repo_id, "dddddddddd"])
    assert ids == frozenset({BILLING.repo_id})


@pytest.mark.parametrize(
    "text",
    [
        "https://alice:s3cret@github.com/acme/nothing:x.py",
        "https://alice:s3cret@github.com/acme/nothing?x=1:x.py",
        "/srv/repos/billing:x.py",
        "acme/bill\x1bing:x.py",
        "acme/billing:gone\x07.py",
        "acme/billing:models/customer.py#Cus\u202etomer",
        "acme/billing:a`b:c.py",
    ],
)
async def test_a_refusal_quotes_what_the_ref_sent_and_the_ledger_keeps_none_of_it(
    world: World, text: str
) -> None:
    error = await _refused(text)
    assert error.message.startswith(f"Not registered: code ref 1 {quoted_name(text)}")
    assert not any(c in error.message for c in "\x1b\x07\u202e")
    # The call ledger's row keeps the message with every quoted span removed.
    _cls, kept = bounded_error(error)
    assert kept.startswith("Not registered: code ref 1 '…'")
    assert not any(part in kept for part in ("alice", "s3cret", "/srv/", "acme/", "`"))


@pytest.fixture
def stored_repos(monkeypatch: pytest.MonkeyPatch, world: World) -> set[str]:
    """The repository ids still configured, as `stored_repository` answers them."""
    configured = {BILLING.repo_id}

    def stored_repository(_org: str, repo_id: str) -> Repository | None:
        return world.repos.get(repo_id) if repo_id in configured else None

    monkeypatch.setattr(code_refs, "stored_repository", stored_repository)
    return configured


async def test_a_stored_ref_resolves_with_no_caller_at_the_indexed_head(
    world: World, stored_repos: set[str]
) -> None:
    world.readable = set()  # no caller: the system path reads no grant
    found = await code_refs.resolve_stored("acme", f"{B}:models/customer.py#Customer")
    assert found is not None
    assert (found.code_namespace, found.qualified_name, found.head) == (
        "code-billing",
        "Customer",
        HEAD,
    )
    assert (found.symbol_kind, found.def_kind, found.signature) == ("class", "container", "class C")
    file = await code_refs.resolve_stored("acme", f"{B}:models/customer.py")
    assert file is not None and (file.qualified_name, file.def_kind) == ("", "file")


async def test_a_stored_ref_the_index_no_longer_holds_still_gets_a_row_to_settle(
    world: World, stored_repos: set[str]
) -> None:
    # its pending row's baseline settles it unresolved
    found = await code_refs.resolve_stored("acme", f"{B}:models/gone.py#Customer")
    assert found is not None
    assert (found.qualified_name, found.symbol_kind, found.def_kind) == ("Customer", "", "leaf")


async def test_a_stored_ref_of_a_repository_gone_or_unindexed_resolves_to_nothing(
    world: World, stored_repos: set[str]
) -> None:
    assert await code_refs.resolve_stored("acme", f"{WEB.repo_id}:app.py") is None
    world.heads = {}
    assert await code_refs.resolve_stored("acme", f"{B}:models/customer.py") is None


async def test_a_stored_ref_raises_while_the_registry_is_unread(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    from server.code.app import repo_scope

    def unread(_org: str) -> Any:
        raise RegistryUnread("down")

    monkeypatch.setattr(repo_scope, "repositories_by_id", unread)
    with pytest.raises(RegistryUnread):
        await code_refs.resolve_stored("acme", f"{B}:models/customer.py")


def test_a_stored_repository_needs_its_configured_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app import repo_scope

    configured = {"code-billing"}
    monkeypatch.setattr(repo_scope, "repositories_by_id", lambda _org: {B: BILLING})
    monkeypatch.setattr(
        repo_scope, "repo_for_namespace", lambda _o, cns: object() if cns in configured else None
    )
    assert repo_scope.stored_repository("acme", B) == BILLING
    assert repo_scope.stored_repository("acme", WEB.repo_id) is None
    configured.clear()  # its id is still known, its entry no longer configured
    assert repo_scope.stored_repository("acme", B) is None


def test_only_a_persisted_retirement_retires_a_code_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import repo_scope

    page = {("acme", "code-billing"), ("acme", "code-web")}
    configured = {"code-web"}
    monkeypatch.setattr(repo_scope, "page_namespaces", lambda: page)
    monkeypatch.setattr(
        repo_scope, "repo_for_namespace", lambda _o, cns: object() if cns in configured else None
    )
    assert repo_scope.retired_code_namespace("acme", "code-billing")
    # configured again, or only absent from this replica's configuration: not retired
    assert not repo_scope.retired_code_namespace("acme", "code-web")
    assert not repo_scope.retired_code_namespace("acme", "code-absent")
