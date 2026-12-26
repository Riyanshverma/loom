"""A source suggestion belongs to one complete checkout and never overrides a catalog answer."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from typing import Any

import pytest
from loom.file_catalog import FileCatalog, from_files

_COMMIT = "a" * 40
_CHARGE = "Where does checkout record the invoice currency before rounding fractional charges?"
_RETRY = "Where does the pending notification queue resume delivery after a temporary outage?"
_SOURCES = {
    "src/jobs.py": (
        "def process_order(checkout):\n"
        "    currency = checkout.record_invoice_currency()\n"
        "    return rounding.fractional_charges(currency)\n"
    ),
    "src/worker.py": (
        "def flush():\n"
        "    if temporary_outage():\n"
        "        pending_notification_queue.resume_delivery()\n"
    ),
    "src/empty.py": "",
}


def _row(path: str, source: str) -> dict[str, Any]:
    name = source.split("(", 1)[0].removeprefix("def ")
    loc = source.count("\n") + 1
    return {
        "path": path,
        "loc": loc,
        "size_bytes": len(source.encode()),
        "indexed_commit": "b" * 40,
        "declarations": [
            {
                "name": name,
                "qualified_name": path[:-3].replace("/", ".") + "::" + name,
                "kind": "function",
                "start_line": 1,
                "end_line": loc,
                "tier": "treesitter",
            }
        ]
        if name
        else [],
    }


def _catalog(sources: dict[str, str], **first: Any) -> FileCatalog:
    rows = [_row(p, s) for p, s in sources.items()]
    rows[0].update(first)
    rows.extend([_row("src/tests/test_orders.py", ""), _row("src/notes.md", "")])
    reply = {
        "files": rows,
        "total": len(rows),
        "truncated": False,
        "as_of": {"commit": _COMMIT, "status": "fresh"},
    }
    catalog = from_files("org", "code-a", reply, path_prefix="src/")
    assert catalog is not None
    return catalog


def test_local_source_answers_only_the_questions_that_names_leave_open():
    sources = dict(_SOURCES)
    catalog = _catalog(sources)
    assert catalog.source_paths == tuple(sources)
    assert not catalog.shortlist(_CHARGE, expected_commit=_COMMIT)
    assert not catalog.shortlist(_RETRY, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    sources.clear()
    assert local.shortlist(_CHARGE, expected_commit=_COMMIT) == ("src/jobs.py",)
    assert local.shortlist(_RETRY, expected_commit=_COMMIT) == ("src/worker.py",)
    assert not catalog.shortlist(_RETRY, expected_commit=_COMMIT)
    assert "currency" not in repr(local) and "jobs.py" not in repr(local)
    with pytest.raises(FrozenInstanceError):
        local.catalog = catalog


def test_published_html_does_not_disable_source_selection():
    catalog = _catalog({**_SOURCES, "src/_site/readme/index.html": ""})
    assert catalog.source_paths == tuple(_SOURCES)
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(_CHARGE, expected_commit=_COMMIT) == ("src/jobs.py",)


def test_exact_named_linked_and_topic_decisions_win():
    sources = {
        **_SOURCES,
        "src/jobs.py": _SOURCES["src/jobs.py"].replace("process_order", "start_job"),
    }
    catalog = _catalog(sources)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    for question in (
        "start_job",
        "Does start_job call src.worker.flush?",
        "jobs and the pending notification queue resume delivery",
    ):
        expected = catalog.shortlist(question, expected_commit=_COMMIT)
        assert expected
        assert local.shortlist(question, expected_commit=_COMMIT) == expected


def test_an_exact_definition_question_needs_no_passage_support():
    catalog = _catalog(_SOURCES)
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist("Where is process_order defined?", expected_commit=_COMMIT) == (
        "src/jobs.py",
    )
    assert not local.shortlist("Where is process_order defined?", expected_commit="b" * 40)


def test_source_and_name_lookups_both_check_the_callers_revision():
    catalog = _catalog(_SOURCES)
    assert catalog.with_sources(_SOURCES, expected_commit="b" * 40) is None
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    for question in (_CHARGE, "process_order"):
        assert local.shortlist(question, expected_commit="b" * 40) == ()


@pytest.mark.parametrize(
    "other", ["other/orders.py", "src/tests/test_orders.py", "src/notes.md", "../elsewhere.py"]
)
def test_only_the_exact_set_of_implementation_paths_can_compete(other):
    catalog = _catalog(_SOURCES)
    missing = dict(_SOURCES)
    del missing["src/empty.py"]
    for sources in [missing, {**missing, other: ""}, {**_SOURCES, other: ""}]:
        assert catalog.with_sources(sources, expected_commit=_COMMIT) is None


@pytest.mark.parametrize("end", ["", "\n", "\r\n"])
def test_index_counts_utf8_bytes_and_lf_separators(end):
    sources = {**_SOURCES, "src/empty.py": "", "src/labels.py": f"def name(): return 'café'{end}"}
    catalog = _catalog(sources)
    assert catalog.with_sources(sources, expected_commit=_COMMIT) is not None
    for bad in ("", "def name(): return 'cafe'" + end, None, b"not text", "\udcff"):
        assert (
            catalog.with_sources({**sources, "src/labels.py": bad}, expected_commit=_COMMIT) is None
        )
    changed = _SOURCES["src/jobs.py"].replace("\n", " ", 1)
    assert (
        catalog.with_sources({**sources, "src/jobs.py": changed}, expected_commit=_COMMIT) is None
    )


@pytest.mark.parametrize("size", [True, -1, None, 0, "99", 2**32])
def test_unusable_metadata_does_not_invalidate_the_base_catalog(size):
    catalog = _catalog(_SOURCES, size_bytes=size)
    assert catalog.with_sources(_SOURCES, expected_commit=_COMMIT) is None
    assert catalog.shortlist("process_order", expected_commit=_COMMIT) == ("src/jobs.py",)


@pytest.mark.parametrize(
    "query",
    [
        "checkout currency",
        "invoice invoice invoice currency currency",
        "Where does checkout record the invoice currency and where does the queue drain?",
        "Which files record the invoice currency before rounding fractional charges?",
        "Trace checkout through recording invoice currency before rounding fractional charges.",
        "Show checkout recording invoice currency and the definition of rounding fractional charges.",
        "Which tests record the invoice currency before rounding fractional charges?",
        "Which docs describe checkout recording invoice currency before rounding fractional charges?",
        "Where does AnotherProcessor record invoice currency before rounding fractional charges?",
        "Where does unknown_method record invoice currency before rounding fractional charges?",
        "Where does unknown() record invoice currency before rounding fractional charges?",
        "Where does `unknown` record invoice currency before rounding fractional charges?",
        "Where does src/helper.py record invoice currency before rounding fractional charges?",
        "Where does checkout skip rounding fractional charges, not record invoice currency?",
        _CHARGE + " " + _RETRY,
        _CHARGE + " à",
        _CHARGE + "\0",
        _CHARGE + " x" * 128,
    ],
)
def test_weak_unsupported_or_multiple_questions_stay_open(query):
    catalog = _catalog(_SOURCES)
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(query, expected_commit=_COMMIT) == ()


def test_an_equally_strong_document_or_a_competing_passage_rules_out_a_choice():
    rival = _SOURCES["src/jobs.py"].replace("process_order", "replay_order")
    for copy in (rival, rival + "    inspect(checkout)\n"):
        sources = {**_SOURCES, "src/parallel.py": copy}
        local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
        assert local is not None
        assert local.shortlist(_CHARGE, expected_commit=_COMMIT) == ()


def test_bound_each_source_and_the_whole_snapshot_before_ranking():
    for extra in (
        {"src/null.py": "def invalid(): return '\x00'"},
        {"src/big.py": "def huge(): pass\n#" + "x" * (256 * 1024)},
        {"src/terms.py": "def many(): pass\n#" + "id " * 65_536},
        {f"src/m{i}.py": "def work(): pass\n#" + "x" * (250 * 1024) for i in range(17)},
        {f"src/t{i}.py": "def work(): pass\n#" + "id " * 60_000 for i in range(9)},
    ):
        sources = {**_SOURCES, **extra}
        assert _catalog(sources).with_sources(sources, expected_commit=_COMMIT) is None


def test_one_source_must_support_each_part_of_a_list():
    local = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    for one in (
        "Where does checkout record invoice currency and round fractional charges?",
        "Where does checkout record invoice currency as well as round fractional charges?",
        "Where does checkout record invoice currency, process an order, and round fractional charges?",
        "Where does checkout record invoice currency before it rounds fractional charges?",
    ):
        assert local.shortlist(one, expected_commit=_COMMIT) == ("src/jobs.py",)
    for split in (
        "Where does checkout record invoice currency and resume delivery?",
        "Where does checkout record invoice currency and finalize purchases?",
        "Where does checkout record invoice currency and how are fractional charges rounded?",
        "Where does checkout record invoice currency and the code that rounds fractional charges?",
    ):
        assert local.shortlist(split, expected_commit=_COMMIT) == ()


def test_a_short_match_needs_an_ordered_pair_and_a_term_unique_to_one_source():
    local = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist("invoice currency recorded", expected_commit=_COMMIT) == ("src/jobs.py",)
    for weak in ("currency invoice recorded", "invoice extra currency recorded"):
        assert local.shortlist(weak, expected_commit=_COMMIT) == ()
    sources = {
        **_SOURCES,
        "src/incoming.py": "def read(): return invoice()",
        "src/balance.py": "def build(): return record(currency())",
    }
    shared = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert shared is not None
    assert shared.shortlist("invoice currency recorded", expected_commit=_COMMIT) == ()


def test_scattered_terms_cannot_substitute_for_a_passage():
    separated = ("fallback()\n    " * 50).join(
        (
            "record()",
            "checkout()",
            "invoice()",
            "currency()",
            "rounding()",
            "fractional()",
            "charges()",
        )
    )
    sources = {**_SOURCES, "src/jobs.py": "def process_order():\n    " + separated}
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(_CHARGE, expected_commit=_COMMIT) == ()


def test_unsupported_paths_do_not_silently_shrink_the_catalog():
    sources = {**_SOURCES, "src/logo.png": ""}
    catalog = _catalog(sources)
    assert not catalog.source_paths
    assert catalog.with_sources(sources, expected_commit=_COMMIT) is None
    assert catalog.with_sources(_SOURCES, expected_commit=_COMMIT) is None


def test_named_constant_needs_its_exact_spelling_in_the_winning_passage():
    query = "Where does checkout record the invoice currency when APPLY_CHARGE_LIMIT is set?"
    for check, expected in (
        ("APPLY_CHARGE_LIMIT", ("src/jobs.py",)),
        ("apply_charge_limit", ()),
        ("APPLY_CHARGE_LIMIT_OTHER", ()),
        ("apply.charge.limit", ()),
        ("APPLY_CHARGE_LIMIT\n" + "    fallback()\n" * 50 + "    apply_charge_limit", ()),
    ):
        src = _SOURCES["src/jobs.py"].replace(
            "    currency =", f"    if {check}: pass\n    currency ="
        )
        sources = {**_SOURCES, "src/jobs.py": src}
        local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
        assert local is not None
        assert local.shortlist(query, expected_commit=_COMMIT) == expected


@pytest.mark.parametrize(
    ("name", "spelling", "expected"),
    [
        ("LIMIT", "LIMIT", ("src/jobs.py",)),
        ("LIMIT", "LIMIT_OTHER", ()),
        ("LIMIT", "OTHER_LIMIT", ()),
        ("LIMIT", "Limit", ()),
        ("LIMIT", "limit", ()),
        ("LIMIT", "LIMIT2", ()),
        ("LIMIT2", "LIMIT", ()),
        ("LIMIT2", "LIMIT2", ("src/jobs.py",)),
        ("LIMIT", "LIMIT: pass\n" + "    fallback()\n" * 50 + "    if limit", ()),
    ],
)
def test_a_standalone_constant_must_match_the_same_token_in_the_passage(name, spelling, expected):
    query = f"Where does checkout record the invoice currency when {name} is set?"
    text = _SOURCES["src/jobs.py"].replace(
        "    currency =", f"    if {spelling}.is_set(): pass\n    currency ="
    )
    sources = {**_SOURCES, "src/jobs.py": text}
    catalog = _catalog(sources)
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(query, expected_commit=_COMMIT) == expected


def test_a_caller_cannot_claim_an_explicit_name_declared_elsewhere():
    body = _SOURCES["src/jobs.py"].replace("record_invoice_currency", "recordInvoiceCurrency")
    sources = {
        **_SOURCES,
        "src/jobs.py": body,
        "src/delegate.py": "def recordInvoiceCurrency(): pass\n",
    }
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    query = "Where does checkout use recordInvoiceCurrency before rounding fractional charges?"
    assert local.shortlist(query, expected_commit=_COMMIT) == ()


def test_two_complete_declarations_can_distinguish_an_owner_from_a_caller():
    question = (
        "Where does closing an escrow transaction restore the previous balance after rollback?"
    )
    owner = (
        "def close(): return escrow(rollback(transaction()))\n"
        "def escrow(): return restore(previous_balance())\n"
        "def restore(value): return transaction.rollback(value)\n"
    )
    caller = (
        "def retry():\n"
        "    result = close(escrow(transaction()), restore(previous_balance()), rollback())\n"
        "    return schedule(result, policy, timeout, attempt, region, context, priority)\n"
    )
    _assert_declaration_owner(question, owner, caller)


@pytest.mark.parametrize("action", ["skipped", "running"])
def test_inflected_declarations_match_the_same_words_in_source_and_prose(action):
    question = f"Where are {action} transactions applied to the previous balance after retries?"
    owner = (
        f"def {action}(): return applied(rollback(transaction()))\n"
        "def applied(): return retries(previous_balance())\n"
        "def retries(value): return transaction.rollback(value)\n"
    )
    caller = (
        "def report():\n"
        f"    result = {action}(applied(transaction()), retries(previous_balance()), rollback())\n"
        "    return schedule(result, policy, timeout, attempt, region, context, priority)\n"
    )
    _assert_declaration_owner(question, owner, caller)


def _assert_declaration_owner(question: str, owner: str, caller: str):
    sources = {"src/core.py": owner, "src/retry.py": caller, "src/setup.py": ""}
    declarations = [
        {**_row("src/core.py", line)["declarations"][0], "start_line": i, "end_line": i}
        for i, line in enumerate(owner.splitlines(), start=1)
    ]
    catalog = _catalog(sources, declarations=declarations)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(question, expected_commit=_COMMIT) == ("src/core.py",)


def test_a_reference_to_an_unresolved_symbol_is_not_its_declaration():
    local = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    for query in ("record_invoice_currency", "Where is record_invoice_currency defined?"):
        assert local.shortlist(query, expected_commit=_COMMIT) == ()


def test_a_constant_in_a_tied_best_passage_can_confirm_the_spelling():
    query = "Where does checkout record the invoice currency when APPLY_CHARGE_LIMIT is set?"
    text = _SOURCES["src/jobs.py"] + "    if apply_charge_limit and APPLY_CHARGE_LIMIT: pass\n"
    sources = {**_SOURCES, "src/jobs.py": text}
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(query, expected_commit=_COMMIT) == ("src/jobs.py",)


def test_distinct_identifiers_have_a_separate_bound():
    sources = {
        **_SOURCES,
        **{
            f"src/values{i}.py": "def keys():\n    return "
            + ", ".join(f"tag_{i}_{j}" for j in range(17_000))
            for i in range(4)
        },
    }
    catalog = _catalog(sources)
    assert catalog.source_paths
    assert catalog.with_sources(sources, expected_commit=_COMMIT) is None


@pytest.mark.parametrize("path", ["src/.GIT/file.py", "src/Tests/file.py"])
def test_case_insensitive_reserved_paths_are_not_checkout_sources(path):
    sources = {**_SOURCES, path: ""}
    catalog = _catalog(sources)
    assert not catalog.source_paths
    assert catalog.with_sources(sources, expected_commit=_COMMIT) is None


@pytest.mark.parametrize(
    "question",
    [
        "Where does checkout record invoice currency, resume delivery, and round fractional charges?",
        "Where does checkout record invoice currency, resume delivery and round fractional charges?",
        "Where does checkout record invoice currency before rounding fractional charges, as well as resume delivery?",
        "Where does checkout record invoice currency before rounding fractional charges as well as resume delivery?",
        "Where does checkout record invoice currency before rounding fractional charges plus resume delivery?",
        "Where does checkout record invoice currency before rounding fractional charges while resuming delivery?",
        "Where does checkout record invoice currency and round fractional charges before resuming delivery?",
        "Where does checkout record invoice currency and round fractional charges after resuming delivery?",
    ],
)
def test_an_unrelated_list_item_cannot_hide_inside_a_strong_clause(question):
    catalog = _catalog(_SOURCES)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


def test_an_ambiguous_list_item_stays_open():
    sources = {**_SOURCES, "src/other.py": "def retry(): return rounding.fractional_charges()\n"}
    question = "Where does checkout record invoice currency and round fractional charges?"
    catalog = _catalog(sources)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "question",
    [
        "Which file defines Checkout for recording invoice currency before rounding fractional charges?",
        "Where does Checkout record invoice currency before rounding fractional charges?",
        "Checkout records invoice currency before rounding fractional charges",
    ],
)
def test_capitalized_declarations_outweigh_normalized_source_words(question):
    sources = {**_SOURCES, "src/other.py": "def Checkout(): pass\n"}
    catalog = _catalog(sources)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "question",
    [
        "Where is record_invoice_currency defined for fractional charges?",
        "Where is record_invoice_currency implemented for fractional charges?",
        "Show the declaration of record_invoice_currency for fractional charges",
        "Which file defines Checkout for recording invoice currency before rounding fractional charges?",
        "Which file contains the record_invoice_currency function for rounding fractional charges?",
    ],
)
def test_context_cannot_supply_a_missing_declaration(question):
    catalog = _catalog(_SOURCES)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("name", "question"),
    [
        (
            "Checkout",
            "Which file defines Checkout for recording invoice currency before rounding fractional charges?",
        ),
        (
            "record_invoice_currency",
            "Where is record_invoice_currency defined for fractional charges?",
        ),
        (
            "refund",
            "Where is refund defined for recording invoice currency before rounding fractional charges?",
        ),
    ],
)
def test_matching_declarations_can_still_support_definition_questions(name, question):
    sources = {
        **_SOURCES,
        "src/jobs.py": _SOURCES["src/jobs.py"].replace("process_order", name),
    }
    catalog = _catalog(sources)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(question, expected_commit=_COMMIT) == ("src/jobs.py",)
    rival = {**sources, "src/other.py": f"def {name}(): pass\n"}
    ambiguous = _catalog(rival).with_sources(rival, expected_commit=_COMMIT)
    assert ambiguous is not None
    assert not ambiguous.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize("padding", ["\r\n", " " * 256])
def test_source_questions_use_the_catalog_whitespace_rules(padding):
    local = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert local.shortlist(padding + _CHARGE + padding, expected_commit=_COMMIT) == ("src/jobs.py",)
    assert not local.shortlist(_CHARGE.replace("invoice ", "invoice\n"), expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "condition",
    [
        "before it resumes delivery",
        "after the queue resumes delivery",
        "before delivery resumes",
        "when the queue resumes delivery",
        "once it resumes delivery",
        "until delivery resumes",
        "if delivery resumes",
        "after delivery",
        "during delivery",
        "as it resumes delivery",
        "to resume delivery",
        "unless there is an outage",
        "unless there is a delay",
        "in case of an outage",
        "provided there is an outage",
        "assuming there is an outage",
        "on an outage",
    ],
)
def test_a_second_action_needs_its_own_source_support(condition):
    question = f"Where does checkout record invoice currency {condition}?"
    catalog = _catalog(_SOURCES)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "question",
    [
        "Where is refund for checkout invoice currency?",
        "Where does checkout record invoice currency to resume delayed delivery?",
        "Where does checkout record invoice currency to resume delivery?",
        "Where does checkout record invoice currency to resume?",
        "Where does checkout record invoice currency via the queue?",
        "Where does checkout record the temporary invoice currency?",
    ],
)
def test_any_query_word_found_only_in_another_source_blocks_the_suggestion(question: str) -> None:
    sources = {**_SOURCES, "src/other.py": "def refund(): pass\n"}
    catalog = _catalog(sources)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


def test_an_unknown_adjective_alone_does_not_point_to_another_source() -> None:
    local = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    question = "Where does checkout record international invoice currency?"
    assert local.shortlist(question, expected_commit=_COMMIT) == ("src/jobs.py",)


@pytest.mark.parametrize(
    "question",
    [
        "Where can I record the invoice currency before rounding fractional charges?",
        "Where does the checkout record invoice currency before rounding fractional charges?",
        "A checkout can record invoice currency before rounding fractional charges.",
    ],
)
def test_an_article_pronoun_or_verb_can_introduce_a_source_question(question: str) -> None:
    for extra in ("", "def I(): pass\n", "def A(): pass\n"):
        sources = {**_SOURCES, "src/other.py": extra}
        catalog = _catalog(sources)
        assert not catalog.shortlist(question, expected_commit=_COMMIT)
        local = catalog.with_sources(sources, expected_commit=_COMMIT)
        assert local is not None
        assert local.shortlist(question, expected_commit=_COMMIT) == ("src/jobs.py",)


@pytest.mark.parametrize(
    "question",
    [
        "Where does the refund record store invoice currency?",
        "Does the refund record contain invoice currency?",
        "Where is the customer refund record containing invoice currency?",
        "Where does refund record invoice currency?",
        "Where does the cart handle invoice currency before rounding fractional charges?",
    ],
)
def test_the_subject_of_a_question_must_also_have_source_support(question: str) -> None:
    local = _catalog(_SOURCES).with_sources(_SOURCES, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize("flag", ["A", "I", "B"])
def test_a_single_letter_in_a_flag_check_is_not_an_article_or_pronoun(flag: str) -> None:
    body = _SOURCES["src/jobs.py"].replace(
        "    currency =", "    if ENABLED.is_set(): pass\n    currency ="
    )
    sources = {
        **_SOURCES,
        "src/jobs.py": body,
        "src/settings.py": f"def tune():\n    {flag} = True\n    return {flag}\n",
    }
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    for preface in ("Where does checkout", "Where can I"):
        question = f"{preface} record the invoice currency when {flag} is set?"
        assert not local.shortlist(question, expected_commit=_COMMIT)
    question = f"Where does checkout record invoice currency using {flag}?"
    assert not local.shortlist(question, expected_commit=_COMMIT)


def test_a_purpose_or_target_needs_support_even_when_its_words_are_missing_or_shared() -> None:
    sources = {
        **_SOURCES,
        "src/jobs.py": _SOURCES["src/jobs.py"] + "    refund()\n",
        "src/other.py": "def refund(): pass\n",
    }
    local = _catalog(sources).with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    for question in (
        "Where is refund for checkout invoice currency?",
        "Where is rebate for checkout invoice currency?",
        "Where does checkout record invoice currency to finalize purchases?",
        "Where does checkout record invoice currency for scheduled settlement?",
    ):
        assert not local.shortlist(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "question",
    [
        "Where is refund defined for Checkout invoice currency?",
        "Where is refund implemented for Checkout invoice currency?",
        "Which file declares refund for Checkout invoice currency?",
        "Show the definition of refund for Checkout invoice currency",
        "Where does Checkout implement refund for invoice currency?",
        "Where is refund in Checkout defined for invoice currency?",
        "Where is the refund method on Checkout for invoice currency?",
        "Which file contains the refund method on Checkout for invoice currency?",
        "Which file contains the refund function for recording invoice currency before rounding fractional charges?",
        "What about the refund class on Checkout for invoice currency?",
        "Which file contains the refund procedure on Checkout for invoice currency?",
        "Which file holds the refund routines on Checkout for invoice currency?",
        "Where can I see the refund record on Checkout for invoice currency?",
        "Which file contains the refund record with checkout invoice currency?",
        "Where is the refund record containing invoice currency?",
        "Where can I see the refund interface on Checkout for invoice currency?",
    ],
)
@pytest.mark.parametrize("other", ["def refund(): pass\n", ""])
def test_the_contextual_name_cannot_stand_in_for_the_requested_declaration(question, other):
    sources = {
        **_SOURCES,
        "src/jobs.py": _SOURCES["src/jobs.py"].replace("process_order", "Checkout"),
        "src/other.py": other,
    }
    catalog = _catalog(sources)
    assert not catalog.shortlist(question, expected_commit=_COMMIT)
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    assert not local.shortlist(question, expected_commit=_COMMIT)


_TWO_STEPS = (
    "Where does checkout record the invoice currency "
    "and where does the notification queue resume delivery?"
)
_PAIR = ("src/jobs.py", "src/worker.py")
_QUEUE = {
    _PAIR[0]: _SOURCES[_PAIR[0]].replace("process_order", "write_invoice"),
    _PAIR[1]: _SOURCES[_PAIR[1]].replace("flush", "send_notification"),
    "src/empty.py": "def cache():\n    pass\n",
}


def _preview(paths: tuple[str, ...] = _PAIR) -> dict[str, Any]:
    return {
        "as_of": {"status": "fresh", "commit": _COMMIT},
        "retrieval_risk": "low",
        "results": [
            {
                "namespace": "code-a",
                "path": path,
                "symbol": _row(path, _QUEUE[path])["declarations"][0]["qualified_name"],
                "via": "both",
                "body": "1\t" + _QUEUE[path].splitlines()[0] + "\n",
                "granularity": "preview",
                "elided": False,
                "next": "code.read expected_commit=" + _COMMIT,
                "start_line": 1,
                "end_line": 1,
                "kind": "function",
            }
            for path in paths
        ],
    }


async def _select(
    preview: dict[str, Any],
    query: str = _TWO_STEPS,
    sources: dict[str, str] = _QUEUE,
    *,
    org: str = "org",
    linked: bool = False,
    namespace: str = "code-a",
) -> tuple[str, ...]:
    from unittest.mock import AsyncMock, Mock

    from loom.code import CodeClient

    catalog = _catalog(sources)
    if linked:
        files = [_row(path, text) | {"links": []} for path, text in sources.items()]
        for entry in files:
            text = sources[entry["path"]]
            if "\ndef " in text:
                line = text.splitlines()[-1]
                extra = _row(entry["path"], line)["declarations"][0]
                extra["start_line"] = extra["end_line"] = len(text.splitlines())
                entry["declarations"].append(extra)
        files[0]["links"] = [[0, 1, 0, "calls"]]
        extended = from_files(
            "org",
            "code-a",
            {
                "files": files,
                "total": len(files),
                "truncated": False,
                "as_of": {"status": "fresh", "commit": _COMMIT},
            },
            include_links=True,
        )
        assert extended is not None and extended._links
        catalog = extended
    local = catalog.with_sources(sources, expected_commit=_COMMIT)
    assert local is not None
    agent = Mock(org=org)
    agent.transport.post = AsyncMock(return_value=preview)
    result = await CodeClient(agent).file_selection(query, namespace=namespace, sources=local)
    assert result.preview is preview
    request = agent.transport.post.await_args.args[1]
    assert request["query"] == query and "sources" not in request
    assert result.path is None
    agent.transport.post.assert_awaited_once()
    return result.shortlist


@pytest.mark.parametrize(
    "question",
    [
        _TWO_STEPS,
        "Show where checkout records the invoice currency and where the notification queue resumes delivery.",
        "Trace a checkout from recording the invoice currency to resuming notification delivery.",
        "Follow the invoice currency from checkout through the pending notification queue.",
    ],
)
async def test_live_preview_and_source_ranking_agree_on_two_files(question: str) -> None:
    assert await _select(_preview(), question) == _PAIR
    reverse = _PAIR[::-1] + ("src/empty.py",)
    assert await _select(_preview(reverse), question) == _PAIR[::-1]


@pytest.mark.parametrize(
    "question",
    [
        "Where does checkout record the invoice currency?",
        "Show where checkout records the invoice currency and where the queue resumes delivery.",
        _TWO_STEPS + " Where is the shipping label?",
        _TWO_STEPS[:-1] + ". What validates the shipping label?",
        "Show where checkout records the invoice currency and where the notification queue resumes delivery. Why is shipping delayed?",
        _TWO_STEPS[:-1] + " and how do I disable it?",
        _TWO_STEPS.replace("checkout", "unknown.module checkout"),
        _TWO_STEPS.replace("and where", "or where"),
        _TWO_STEPS.replace("does checkout", "doesn't checkout"),
        _TWO_STEPS.replace("does checkout", "doesn’t checkout"),
        _TWO_STEPS.replace("does checkout", "does not checkout"),
        _TWO_STEPS.replace("does checkout", "can't checkout"),
        _TWO_STEPS.replace("does checkout", "can’t checkout"),
        _TWO_STEPS.replace("does checkout", "cannot checkout"),
        _TWO_STEPS.replace("notification queue", "test notification queue"),
        _TWO_STEPS.replace("resume delivery", "resume delivery without locks"),
        _TWO_STEPS.replace("the notification queue resume delivery", "it run"),
        _TWO_STEPS.replace("the notification queue resume delivery", "a printer load paper"),
        _TWO_STEPS.replace("the notification queue resume delivery", "checkout record the invoice"),
        _TWO_STEPS.replace("the notification queue", "cache_data and the notification queue"),
        "Explain Query.where and WHERE clauses in checkout and notification delivery.",
        "Follow the checkout invoice currency and resume notification delivery.",
        "Where " * 48 + _TWO_STEPS,
    ],
)
async def test_a_pair_needs_two_supported_requests(question: str) -> None:
    assert not await _select(_preview(), question)


async def test_source_confirmation_stays_in_one_scope_revision_and_live_ranking() -> None:
    assert not await _select(_preview(), org="other")
    preview = _preview()
    for row in preview["results"]:
        row["namespace"] = "code-b"
    assert not await _select(preview, namespace="code-b")
    preview = _preview()
    preview["as_of"]["commit"] = "c" * 40
    for row in preview["results"]:
        row["next"] = "code.read expected_commit=" + "c" * 40
    assert not await _select(preview)
    for change in ({"degraded": True}, {"retrieval_risk": "high"}, {"partial": True}):
        assert not await _select(_preview() | change)
    preview = _preview()
    preview["results"][1]["via"] = "lexical"
    assert not await _select(preview)
    assert not await _select(_preview(_PAIR[:1]))
    assert not await _select(_preview((_PAIR[0], "src/empty.py", _PAIR[1])))
    assert not await _select(
        _preview(_PAIR + ("src/empty.py",)), sources=dict(list(_QUEUE.items())[:2])
    )


async def test_a_caller_repeating_the_whole_request_cannot_supply_both_ends() -> None:
    duplicate = _QUEUE | {_PAIR[0]: _QUEUE[_PAIR[0]] + _QUEUE[_PAIR[1]]}
    assert not await _select(_preview(), sources=duplicate)
    rival = _QUEUE | {"src/other.py": _QUEUE[_PAIR[1]]}
    assert not await _select(_preview(), sources=rival)


async def test_only_a_relevant_link_can_confirm_two_files_repeating_the_same_terms() -> None:
    shared = "    # Checkout record invoice currency and notification queue resume delivery.\n"
    sources = {k: v + shared for k, v in _QUEUE.items() if k in _PAIR}
    assert not await _select(_preview(), sources=sources)
    assert await _select(_preview(), sources=sources, linked=True) == _PAIR
    unrelated = {
        _PAIR[0]: sources[_PAIR[0]].replace("write_invoice", "send_batch")
        + "def write_invoice(): pass\n",
        _PAIR[1]: sources[_PAIR[1]].replace("send_notification", "flush")
        + "def send_notification(): pass\n",
    }
    assert not await _select(_preview(), sources=unrelated, linked=True)
    unrelated[_PAIR[0]] = unrelated[_PAIR[0]].replace("send_batch", "fetch_invoice_logo")
    preview = _preview()
    for row in preview["results"]:
        source = unrelated[row["path"]]
        row["symbol"] = _row(row["path"], source)["declarations"][0]["qualified_name"]
        row["body"] = "1\t" + source.splitlines()[0] + "\n"
    assert not await _select(preview, sources=unrelated, linked=True)


@pytest.mark.parametrize(
    "target",
    [
        "`Refund`",
        "Refund",
        "REFUND",
        "`refund`",
        "refund_work",
        "RefundWork",
    ],
)
async def test_preview_pair_cannot_ignore_a_named_declaration_in_another_file(target: str) -> None:
    sources = _QUEUE | {"src/other.py": f"def {target.strip('`')}(): pass\n"}
    query = _TWO_STEPS.replace("checkout", target)
    assert not await _select(_preview(), query, sources)


@pytest.mark.parametrize("word", ["`missing`", "`Refund`", "refund"])
async def test_preview_pair_does_not_identify_a_missing_definition(word: str) -> None:
    question = _TWO_STEPS.replace("does checkout", f"is {word} defined for checkout")
    assert not await _select(_preview(), question)


@pytest.mark.parametrize(
    "spelling",
    ["refund()", "refund(order)", "refund2()", '"refund"', "'refund'", "“refund”", "‘refund’"],
)
async def test_a_call_or_quoted_name_is_not_a_prose_handoff(spelling: str) -> None:
    name = "refund2" if "2" in spelling else "refund"
    sources = _QUEUE | {"src/other.py": f"def {name}(): pass\n"}
    assert not await _select(_preview(), _TWO_STEPS.replace("checkout", spelling), sources)
