"""`repr(settings)` shows a secret field's length, never its value."""

from __future__ import annotations

import json
import re

import pytest
from pydantic import ValidationError

from server.settings import Settings, rerank_unmatched
from server.settings._env import is_secret_field

_SECRET = "s3cr3t-canary-value"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ch_password", _SECRET),
        ("jwt_secret", _SECRET),
        ("sealing_secret", _SECRET),
        ("sealing_secret_previous", _SECRET),
        ("oidc_client_secret", _SECRET),
        ("scim_token", _SECRET),
        ("router_operator_token", "lco_" + "5" * 128),  # its form is fixed
        ("langfuse_admin_token", f"pk:{_SECRET}"),
        ("code_github_token", _SECRET),
        ("tracker_credentials_json", f'{{"src": {{"user": "u", "password": "{_SECRET}"}}}}'),
        ("code_repos_json", f'[{{"namespace": "n", "github_token": "{_SECRET}"}}]'),
        ("otel_exporter_otlp_headers", f"Authorization=Bearer {_SECRET}"),
        ("rerank_endpoint_tokens_json", f'{{"https://rerank.example/v1": "{_SECRET}"}}'),
        ("smtp_url", f"smtps://loom:{_SECRET}@mail.example:465"),
    ],
)
def test_secret_fields_are_masked(field: str, value: str) -> None:
    s = Settings(_env_file=None, **{field: value})  # type: ignore[call-arg]
    assert _SECRET not in repr(s)
    assert _SECRET not in str(s)
    assert f"{field}='<masked, {len(value)} chars>'" in repr(s)


def test_a_rerank_endpoint_token_is_masked_and_its_url_map_stays_readable() -> None:
    urls = '{"gw": "https://rerank.example/v1"}'
    s = Settings(  # type: ignore[call-arg]
        _env_file=None,
        rerank_endpoints_json=urls,
        rerank_endpoint_tokens_json=f'{{"https://rerank.example/v1": "{_SECRET}"}}',
    )
    assert _SECRET not in repr(s)
    assert f"rerank_endpoints_json={urls!r}" in repr(s)
    assert s.rerank_endpoint_token("https://rerank.example/v1") == _SECRET
    # A token keyed by a URL no endpoint has loads; its finding names the entry by its
    # place, never the URL or the token.
    lone = Settings(  # type: ignore[call-arg]
        _env_file=None, rerank_endpoint_tokens_json=f'{{"https://x.example/r": "{_SECRET}"}}'
    )
    assert rerank_unmatched(lone) == [
        "LOOM_RERANK_ENDPOINT_TOKENS_JSON: entry 1 names no URL of LOOM_RERANK_ENDPOINTS_JSON, "
        "so its token is sent nowhere"
    ]


def test_a_rerank_token_finds_its_url_whatever_its_trailing_slash() -> None:
    """Fails when a token keyed by its endpoint's URL with a trailing `/` (or the map's URL
    with one and the key without) sends no bearer and reads as naming no endpoint, or when
    two entries naming one URL both load, one of them dropped unseen."""
    for key, url in (
        ("https://rerank.example/v1/", "https://rerank.example/v1"),
        ("https://rerank.example/v1", "https://rerank.example/v1/"),
    ):
        s = Settings(  # type: ignore[call-arg]
            _env_file=None,
            rerank_endpoints_json=json.dumps({"gw": url}),
            rerank_endpoint_tokens_json=json.dumps({key: _SECRET}),
        )
        assert s.rerank_endpoint_token(url) == _SECRET
        assert rerank_unmatched(s) == []
    both = {"https://rerank.example/v1": _SECRET, "https://rerank.example/v1/": "other"}
    with pytest.raises(ValidationError) as refused:
        Settings(_env_file=None, rerank_endpoint_tokens_json=json.dumps(both))  # type: ignore[call-arg]
    assert (
        "LOOM_RERANK_ENDPOINT_TOKENS_JSON: entry 2 names the URL of an earlier entry again"
    ) in str(refused.value)
    assert _SECRET not in str(refused.value) and "rerank.example" not in str(refused.value)


@pytest.mark.parametrize(
    "url",
    [
        f"https://user:{_SECRET}@rerank.example/v1",
        f"https://rerank.example/v1?key={_SECRET}",
        f"https://rerank.example/v1#{_SECRET}",
    ],
    ids=["userinfo", "query", "fragment"],
)
def test_a_rerank_url_carrying_a_credential_stops_the_load_naming_the_entry(url: str) -> None:
    """Fails when the URL map, which listings and the setting audit show, may hold a
    credential, or when the refusal prints the URL."""
    with pytest.raises(ValidationError) as refused:
        Settings(_env_file=None, rerank_endpoints_json=json.dumps({"gw": url}))  # type: ignore[call-arg]
    assert (
        "LOOM_RERANK_ENDPOINTS_JSON: 'gw' carries a credential or a query; a credential goes "
        "in LOOM_RERANK_ENDPOINT_TOKENS_JSON"
    ) in str(refused.value)
    assert _SECRET not in str(refused.value)
    # The token map's own URLs are refused alike, by the entry's place, and not told to
    # move the credential to where it already is.
    with pytest.raises(ValidationError) as refused:
        Settings(_env_file=None, rerank_endpoint_tokens_json=json.dumps({url: "tok"}))  # type: ignore[call-arg]
    assert "LOOM_RERANK_ENDPOINT_TOKENS_JSON: entry 1 carries a credential" in str(refused.value)
    assert "a credential goes in" not in str(refused.value)
    assert _SECRET not in str(refused.value)


def test_non_secret_fields_stay_readable() -> None:
    s = Settings(_env_file=None, tracker_sources_json="{}", clickstack_user_id_keys="uid")  # type: ignore[call-arg]
    assert "tracker_sources_json='{}'" in repr(s)
    assert "clickstack_user_id_keys='uid'" in repr(s)


@pytest.mark.parametrize(
    "bad",
    [
        {"default_namespace": "personal-x", "auth_required": False},  # model-level check
        {"jwt_revocation_max_stale_seconds": 5, "jwt_revocation_cache_ttl_seconds": 30},
        {"ch_port": "not-a-port"},  # field-level type error
    ],
)
def test_a_load_error_names_the_field_never_the_environment(bad: dict[str, object]) -> None:
    """A model-level check's error must not print every value it was handed,
    or one bad setting puts the ClickHouse password in the boot log."""
    with pytest.raises(ValueError) as ei:
        Settings(_env_file=None, ch_password=_SECRET, jwt_secret=_SECRET, **bad)  # type: ignore[arg-type]
    text = str(ei.value)
    assert _SECRET not in text
    assert "input_value" not in text


# Names with a secret's word in them that hold no secret: TTLs, the token-exchange
# endpoint's parameters, the path of the web port's TLS key, the path of a git proxy's
# password file, what a document write does with a secret it finds, the seconds a read
# counts toward a token's writes.
_NOT_SECRETS = {
    "code_git_proxy_token_file",
    "password_link_ttl_seconds",
    "oauth_access_token_ttl_seconds",
    "auth_delegation_token_ttl_s",
    "inference_token_url",
    "inference_workload_token_file",
    "inference_workload_token_mode",
    "inference_token_audience",
    "inference_token_scope",
    "inference_token_exchange_timeout_s",
    "knowledge_secret_policy_default",
    "labels_token_run_window_s",
    "tls_key_file",
}


def test_every_field_named_for_a_secret_is_a_secret() -> None:
    """A secret the classifier misses is printed by settings.list and accepted from the
    settings file; a new field with one of these words in its name must be one or be
    listed above. `_tokens` and `_token_budget` count tokens and name no secret."""
    named = {
        n
        for n in Settings.model_fields
        if re.search(r"secret|password|api_key|(?:^|_)key(?:_(?:file|previous|path))?$", n)
        or re.search(r"token(?!s(?:_|$)|_budget)", n)
    }
    assert {n for n in named if not is_secret_field(n)} == _NOT_SECRETS
