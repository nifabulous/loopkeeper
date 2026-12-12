"""The effective, non-secret review configuration of a run, and its fingerprint (PRD 3.1 FR-03).

A run record of version 2 carries ``config``: what decides which model reads the change and how
(provider, model, material settings, prompt protocol) and a deterministic fingerprint of exactly
that. Equivalent configurations give equal fingerprints. Credentials never enter it, and the API
URL is stored without the user info a URL may carry. The pre-push hook reuses a passing review only
when its fingerprint equals the one the review about to run would have.

Not part of the fingerprint: the API key, the request timeout (it can make a request fail, never
change the answer of one that succeeds), and every per-run input (diff size, trigger, branch).
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
from collections.abc import Mapping
from pathlib import Path

from ..errors import ConfigError
from ..model_binding import Settings
from ..prompt import REVIEW_PROTOCOL
from ..transport import resolve_api_url
from .credentials import resolve_model_and_settings
from .paths import MAX_JSON_BYTES, check_regular_file, config_file

FINGERPRINT_PREFIX = "sha256:"
CONFIG_FIELDS = (
    "protocol",
    "model",
    "api_style",
    "api_url",
    "reasoning_effort",
    "max_output_tokens",
    "max_output_bytes",
    "intent_sha256",
)
LEGACY_CONFIG_FIELDS = CONFIG_FIELDS[:-1]
RECORD_FIELDS = (*CONFIG_FIELDS, "fingerprint")
LEGACY_RECORD_FIELDS = (*LEGACY_CONFIG_FIELDS, "fingerprint")
_DEFAULT_PORTS = {"https": 443, "http": 80}


def effective_api_url(api_style: str, api_base_url: str | None) -> str:
    """The URL a request goes to, normalized and without user info.

    ``None`` gives the style's default URL, so leaving the URL unset and naming the default are
    one configuration. Scheme and host are lower-cased, a default port and trailing slashes are
    dropped, and user info is removed.
    """
    parts = urllib.parse.urlsplit(resolve_api_url(api_style, api_base_url))
    if parts.query or parts.fragment:
        # Settings and the transport refuse these today. Were that ever relaxed, dropping them here would give
        # two endpoints (two tenants, say) one fingerprint, so refuse instead.
        raise ConfigError("API base URL must not carry a query or fragment")
    host = parts.hostname or ""  # urlsplit already lower-cases the scheme and the host
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        raise ConfigError("API base URL has an invalid port") from None
    netloc = host if port is None or port == _DEFAULT_PORTS.get(parts.scheme) else f"{host}:{port}"
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))


def without_url_userinfo(url: str) -> str:
    """Return ``url`` with any username and password removed from its authority.

    This is deliberately a URL-aware operation rather than generic text redaction: endpoint
    display must never expose URL credentials, while the endpoint itself remains readable.
    """
    parts = urllib.parse.urlsplit(url)
    if "@" not in parts.netloc:
        return url
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        raise ConfigError("API base URL has an invalid port") from None
    netloc = host if port is None else f"{host}:{port}"
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


_MIN_PART = 4  # a shorter user name or password would garble the text around it more than it would hide


def url_secrets(api_base_url: str | None) -> tuple[str, ...]:
    """The user info of a URL, whole and in parts (and unquoted), so error text can be redacted of it.

    The whole user info is always listed; its user name and password are listed on their own when they
    are at least ``_MIN_PART`` characters, so a one-letter part does not redact every such letter.
    """
    if not api_base_url:
        return ()
    userinfo = urllib.parse.urlsplit(api_base_url).netloc.rpartition("@")[0]
    if not userinfo:
        return ()
    found = {userinfo, urllib.parse.unquote(userinfo)}
    for part in userinfo.split(":"):
        found.update(value for value in (part, urllib.parse.unquote(part)) if len(value) >= _MIN_PART)
    return tuple(sorted((value for value in found if value), key=len, reverse=True))


def config_file_url_secrets(env: Mapping[str, str]) -> tuple[str, ...]:
    """The user info of the API URL the local config file holds, read leniently.

    A bad URL in the config file is quoted by the error that rejects it, before the settings it belongs
    to exist, so its user info has to be known first. The file must pass what the real read requires
    (a regular file, not a symlink, within ``MAX_JSON_BYTES``); any problem means none, and the real
    read reports it in its own words.
    """
    try:
        path = config_file(env)
        check_regular_file(path, "local config")
        if path.stat().st_size > MAX_JSON_BYTES:
            return ()
        data = json.loads(path.read_text(encoding="utf-8"))
        url = data.get("api_base_url") if isinstance(data, dict) else None
        return url_secrets(url) if isinstance(url, str) else ()
    except Exception:  # noqa: BLE001 - best effort; the real read reports its own errors
        return ()


def review_configuration(model: str, settings: Settings) -> dict[str, object]:
    """The material, non-secret configuration of a review, in the form that is fingerprinted."""
    return {
        "protocol": REVIEW_PROTOCOL,
        "model": model,
        "api_style": settings.api_style,
        "api_url": effective_api_url(settings.api_style, settings.api_base_url),
        "reasoning_effort": settings.reasoning_effort,
        "max_output_tokens": settings.max_output_tokens,
        "max_output_bytes": settings.max_output_bytes,
    }


def fingerprint(configuration: Mapping[str, object]) -> str:
    fields = CONFIG_FIELDS if "intent_sha256" in configuration else LEGACY_CONFIG_FIELDS
    canonical = json.dumps({name: configuration[name] for name in fields}, sort_keys=True, separators=(",", ":"))
    return FINGERPRINT_PREFIX + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def config_record(model: str, settings: Settings, *, intent_sha256: str | None = None) -> dict[str, object]:
    """The config field of a run record, including optional advisory intent identity."""
    configuration = review_configuration(model, settings)
    if intent_sha256 is not None and (not isinstance(intent_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", intent_sha256)):
        raise ValueError("intent_sha256 must be a 64-character hex digest")
    if intent_sha256 is not None:
        configuration["intent_sha256"] = intent_sha256
    return {**configuration, "fingerprint": fingerprint(configuration)}


def check_config_record(value: object) -> dict[str, object]:
    """Validate the ``config`` field of a run record; raise ``ValueError`` saying what is wrong.

    The fingerprint must be the one its own fields give, so an edited record cannot claim a
    configuration it was not made with by changing only part of it. The shape is checked, not the
    values: a later release may drop an API style or an effort level, and records made with it
    must stay readable.
    """
    if not isinstance(value, dict):
        raise ValueError("config does not have exactly the fields " + ", ".join(RECORD_FIELDS))
    fields = CONFIG_FIELDS if set(value) == set(RECORD_FIELDS) else LEGACY_CONFIG_FIELDS
    if set(value) != set(fields) | {"fingerprint"}:
        raise ValueError("config does not have exactly the fields " + ", ".join(fields))
    for name in ("model", "api_style", "api_url", "reasoning_effort", "fingerprint"):
        if not isinstance(value[name], str) or not value[name]:
            raise ValueError(f"config {name} is not text")
    for name in ("protocol", "max_output_tokens", "max_output_bytes"):
        if not isinstance(value[name], int) or isinstance(value[name], bool) or value[name] < 1:
            raise ValueError(f"config {name} is not a positive integer")
    if "intent_sha256" in fields and value["intent_sha256"] is not None and (
        not isinstance(value["intent_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["intent_sha256"])
    ):
        raise ValueError("config intent_sha256 is not a valid digest")
    if "@" in urllib.parse.urlsplit(str(value["api_url"])).netloc:
        raise ValueError("config api_url carries user info")
    if fingerprint(value) != value["fingerprint"]:
        raise ValueError("config fingerprint does not match its fields")
    return value


def current_fingerprint(env: Mapping[str, str], work_tree: Path) -> str | None:
    """The fingerprint the next ``local-review`` here would record, or None when it cannot be told.

    Resolved from the environment and the local config exactly as ``local-review`` resolves them
    (the hook passes no flags), without reading the API key. No model bound, or a configuration
    that does not resolve, is None: nothing then satisfies a cache check, and the review that
    follows reports the problem in its own words.
    """
    try:
        settings, model = resolve_model_and_settings({}, env, config_file(env), work_tree)
        if model is None:
            return None
        return str(config_record(model, settings)["fingerprint"])
    except (ValueError, OSError):  # ConfigError, TrustError and SecurityError are ValueErrors
        return None
