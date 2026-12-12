"""The review configuration identity: normalization, fingerprint, and the record's ``config`` (PRD 3.1 FR-03)."""

from __future__ import annotations

import dataclasses
import json

import pytest

from loopkeeper.local.config_identity import (
    LEGACY_CONFIG_FIELDS,
    check_config_record,
    config_record,
    effective_api_url,
    fingerprint,
    review_configuration,
    url_secrets,
    without_url_userinfo,
)
from loopkeeper.errors import ConfigError
from loopkeeper.model_binding import Settings
from loopkeeper.prompt import REVIEW_PROTOCOL
from loopkeeper.transport import CHAT_COMPLETIONS_API_URL, RESPONSES_API_URL


SETTINGS = Settings(max_output_tokens=32_000, max_output_bytes=50_000)


# --- the effective URL ---------------------------------------------------------


def test_an_unset_url_is_the_styles_default():
    assert effective_api_url("responses", None) == RESPONSES_API_URL
    assert effective_api_url("chat", None) == CHAT_COMPLETIONS_API_URL


@pytest.mark.parametrize(
    "spelled",
    [
        RESPONSES_API_URL,
        RESPONSES_API_URL + "/",
        "HTTPS://API.OPENAI.COM/v1/responses",
        "https://api.openai.com:443/v1/responses",
        "https://user:secret-token@api.openai.com/v1/responses",
        "https://:secret-token@api.openai.com/v1/responses/",
    ],
)
def test_equivalent_spellings_of_one_url_are_one_url(spelled):
    assert effective_api_url("responses", spelled) == RESPONSES_API_URL


@pytest.mark.parametrize("url", ["https://api.example/v1?tenant=a", "https://api.example/v1#section"])
def test_a_url_with_a_query_or_fragment_never_gets_a_fingerprint(url):
    # Settings and the transport refuse them, so two tenants can never share a fingerprint by accident.
    with pytest.raises(ConfigError, match="query or fragment"):
        Settings(api_base_url=url)
    with pytest.raises(Exception, match="query or fragment"):
        effective_api_url("responses", url)


def test_effective_api_url_refuses_a_query_even_if_the_transport_were_to_allow_one(monkeypatch):
    # Dropping a query silently would give two endpoints one fingerprint; failing is the safe direction.
    monkeypatch.setattr("loopkeeper.local.config_identity.resolve_api_url", lambda style, url: "https://api.example/v1?tenant=a")
    with pytest.raises(ConfigError, match="query or fragment"):
        effective_api_url("responses", "https://api.example/v1?tenant=a")


def test_a_different_port_path_or_host_is_a_different_url():
    base = effective_api_url("responses", "https://example.com/v1/responses")
    assert effective_api_url("responses", "https://example.com:8443/v1/responses") != base
    assert effective_api_url("responses", "https://example.com/v2/responses") != base
    assert effective_api_url("responses", "https://example.org/v1/responses") != base
    assert effective_api_url("responses", "http://localhost:8080/v1") == "http://localhost:8080/v1"
    assert effective_api_url("responses", "http://[::1]:8080/v1") == "http://[::1]:8080/v1"


def test_an_invalid_port_is_a_configuration_error():
    with pytest.raises(ConfigError, match="invalid port"):
        effective_api_url("responses", "https://example.com:99999/v1")


def test_short_user_info_parts_are_not_listed_alone():
    assert url_secrets("https://a:b@example.com/v1") == ("a:b",)  # one letter alone would garble the text around it
    assert set(url_secrets("https://abcd:efgh@example.com/v1")) == {"abcd:efgh", "abcd", "efgh"}


def test_url_secrets_are_the_user_info_in_every_form():
    assert url_secrets(None) == () and url_secrets("https://example.com/v1") == ()
    secrets = url_secrets("https://us%40er:p%3Ass@example.com/v1")
    assert {"us%40er:p%3Ass", "us@er:p:ss", "p%3Ass", "p:ss", "us%40er", "us@er"} <= set(secrets)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://user:password@example.com/v1", "https://example.com/v1"),
        ("https://user:password@[::1]:8443/v1", "https://[::1]:8443/v1"),
        ("https://example.com/v1", "https://example.com/v1"),
    ],
)
def test_without_url_userinfo_removes_credentials_without_generic_redaction(url, expected):
    assert without_url_userinfo(url) == expected


# --- the fingerprint -----------------------------------------------------------


def _fingerprint(model="model-a", **changes) -> str:
    return str(config_record(model, dataclasses.replace(SETTINGS, **changes))["fingerprint"])


def test_equal_configurations_have_equal_fingerprints():
    assert _fingerprint() == _fingerprint()
    assert _fingerprint(api_base_url=RESPONSES_API_URL + "/") == _fingerprint(api_base_url=None)
    assert _fingerprint().startswith("sha256:") and len(_fingerprint()) == len("sha256:") + 64


@pytest.mark.parametrize(
    "changes",
    [
        {"api_style": "chat"},
        {"api_base_url": "https://example.com/v1/responses"},
        {"reasoning_effort": "high"},
        {"max_output_tokens": 16_000},
        {"max_output_bytes": 40_000},
    ],
)
def test_each_material_setting_changes_the_fingerprint(changes):
    assert _fingerprint(**changes) != _fingerprint()


def test_the_model_changes_the_fingerprint():
    assert _fingerprint("model-b") != _fingerprint("model-a")


def test_the_prompt_protocol_changes_the_fingerprint(monkeypatch):
    before = _fingerprint()
    monkeypatch.setattr("loopkeeper.local.config_identity.REVIEW_PROTOCOL", REVIEW_PROTOCOL + 1)
    assert _fingerprint() != before


def test_the_request_timeout_does_not_change_the_fingerprint():
    assert _fingerprint(request_timeout=30) == _fingerprint(request_timeout=900)


def test_the_record_holds_the_configuration_and_nothing_secret():
    record = config_record("model-a", dataclasses.replace(SETTINGS, api_base_url="https://user:tok3n@example.com/v1/responses"))
    text = json.dumps(record)
    assert set(record) == {*LEGACY_CONFIG_FIELDS, "fingerprint"}
    assert "tok3n" not in text and "user" not in text and "@" not in text
    assert record["api_url"] == "https://example.com/v1/responses"
    assert fingerprint(review_configuration("model-a", SETTINGS)) == config_record("model-a", SETTINGS)["fingerprint"]


# --- validating a stored record ------------------------------------------------


def _valid() -> dict:
    return config_record("model-a", SETTINGS)


def test_a_valid_config_passes():
    assert check_config_record(_valid()) == _valid()


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda c: c.pop("model"), "exactly the fields"),
        (lambda c: c.update(extra="x"), "exactly the fields"),
        (lambda c: c.update(model=7), "model is not text"),
        (lambda c: c.update(protocol=True), "protocol is not a positive integer"),
        (lambda c: c.update(max_output_tokens=0), "max_output_tokens is not a positive integer"),
        (lambda c: c.update(api_url="https://user:pw@example.com/v1"), "user info"),
        (lambda c: c.update(model="model-b"), "fingerprint does not match"),
        (lambda c: c.update(fingerprint="sha256:" + "0" * 64), "fingerprint does not match"),
    ],
)
def test_a_config_that_is_wrong_is_refused(mutate, message):
    config = _valid()
    mutate(config)
    with pytest.raises(ValueError, match=message):
        check_config_record(config)
    with pytest.raises(ValueError):
        check_config_record("not a mapping")


def test_a_stored_record_is_judged_on_its_shape_not_on_todays_allowed_values():
    # A later release may drop an API style or an effort level; records made with it must stay readable.
    configuration = {**review_configuration("model-a", SETTINGS), "api_style": "future-style", "reasoning_effort": "ultra"}
    record = {**configuration, "fingerprint": fingerprint(configuration)}
    assert check_config_record(record) == record
