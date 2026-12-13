"""Model settings and API key lookup for local review (spec section 4).

Precedence per setting: CLI flag, then environment, then ``local.json``, then
the local default. The repository's ``.env`` is never read. The API key is
returned in memory only and is never written to ``os.environ``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import ConfigError
from ..model_binding import Settings, resolve_model, resolve_settings
from .paths import check_regular_file, load_json_strict, reject_inside_work_tree

CONFIG_SCHEMA = 1
MAX_API_KEY_FILE_BYTES = 4096
REVIEW_SLOT = "review"

_CONFIG_TYPES: dict[str, type] = {
    "schema": int,
    "model": str,
    "api_base_url": str,
    "api_style": str,
    "max_output_tokens": int,
    "max_output_bytes": int,
    "request_timeout": int,
    "reasoning_effort": str,
    "api_key_file": str,
    "input_cost_per_million_usd_micros": int,
    "output_cost_per_million_usd_micros": int,
}
_ENV_FOR_CONFIG = {
    "model": "LOOPKEEPER_MODEL",
    "api_base_url": "LOOPKEEPER_API_BASE_URL",
    "api_style": "LOOPKEEPER_API_STYLE",
    "max_output_tokens": "LOOPKEEPER_MAX_OUTPUT_TOKENS",
    "max_output_bytes": "LOOPKEEPER_MAX_OUTPUT_BYTES",
    "request_timeout": "LOOPKEEPER_REQUEST_TIMEOUT",
    "reasoning_effort": "LOOPKEEPER_REASONING_EFFORT",
}
_PER_SLOT_MODEL_ENV = "LOOPKEEPER_AGENT_REVIEW_MODEL"
_PRICING_ENV = {
    "input_cost_per_million_usd_micros": "LOOPKEEPER_INPUT_COST_PER_MILLION_USD_MICROS",
    "output_cost_per_million_usd_micros": "LOOPKEEPER_OUTPUT_COST_PER_MILLION_USD_MICROS",
}
LOCAL_DEFAULTS = {"LOOPKEEPER_MAX_OUTPUT_TOKENS": "32000", "LOOPKEEPER_MAX_OUTPUT_BYTES": "50000"}
SETTING_FLAGS = (
    "max_output_tokens",
    "max_output_bytes",
    "request_timeout",
    "reasoning_effort",
    "api_style",
    "api_base_url",
)


@dataclass(frozen=True)
class Pricing:
    """Optional explicit rates, stored as microdollars per million tokens."""

    input_micros_per_million: int
    output_micros_per_million: int

    def estimate(self, usage: Mapping[str, int]) -> int:
        return (
            usage["input_tokens"] * self.input_micros_per_million
            + usage["output_tokens"] * self.output_micros_per_million
            + 500_000
        ) // 1_000_000


@dataclass(frozen=True)
class LocalSettings:
    settings: Settings
    model: str | None
    api_key: str | None = field(repr=False)
    api_key_source: str | None
    pricing: Pricing | None


def load_local_config(path: Path) -> dict[str, object]:
    """Read ``local.json``; absent means empty. Unknown keys and bad types fail."""
    if not path.exists() and not path.is_symlink():
        return {}
    data = load_json_strict(path, "local config")
    if not isinstance(data, dict):
        raise ConfigError(f"local config must be a JSON object: {path}")
    unknown = sorted(set(data) - set(_CONFIG_TYPES))
    if unknown:
        raise ConfigError(f"local config has unknown keys {unknown}: {path}")
    if data.get("schema") != CONFIG_SCHEMA:
        raise ConfigError(f'local config must contain "schema": {CONFIG_SCHEMA}: {path}')
    for key, value in data.items():
        expected = _CONFIG_TYPES[key]
        if expected is int and (not isinstance(value, int) or isinstance(value, bool)):
            raise ConfigError(f"local config key {key!r} must be an integer: {path}")
        if expected is str and (not isinstance(value, str) or not value.strip()):
            raise ConfigError(f"local config key {key!r} must be a non-empty string: {path}")
    return data


def _check_api_key(key: str, source: str) -> str:
    """Refuse keys with inner whitespace or control characters.

    A key file holding a second line (an old key, a comment) would otherwise reach
    the HTTP header, whose error quotes the key in an escaped form that redaction
    cannot match.
    """
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in key):
        raise ConfigError(f"API key from {source} contains whitespace or control characters; it must be one token")
    return key


def _resolve_pricing(config: Mapping[str, object], env: Mapping[str, str]) -> Pricing | None:
    values: dict[str, int | None] = {}
    for key, env_key in _PRICING_ENV.items():
        if env_key in env:
            raw: object = env[env_key]
        elif key in config:
            raw = config[key]
            if type(raw) is not int:
                raise ConfigError(f"{env_key} must be a non-negative integer")
        else:
            raw = None
        if raw is None or raw == "":
            values[key] = None
            continue
        try:
            parsed = int(raw)
        except (TypeError, ValueError):
            raise ConfigError(f"{env_key} must be a non-negative integer") from None
        if parsed < 0 or parsed > 1_000_000_000_000:
            raise ConfigError(f"{env_key} must be between 0 and 1000000000000")
        values[key] = parsed
    input_rate = values["input_cost_per_million_usd_micros"]
    output_rate = values["output_cost_per_million_usd_micros"]
    if input_rate is None and output_rate is None:
        return None
    if input_rate is None or output_rate is None:
        raise ConfigError("input and output pricing must be configured together")
    return Pricing(input_rate, output_rate)


def _read_api_key_file(path: Path, work_tree: Path) -> str:
    resolved = reject_inside_work_tree(path, work_tree, "API key file")
    check_regular_file(resolved, "API key file", private=True)
    raw = resolved.read_bytes()
    if len(raw) > MAX_API_KEY_FILE_BYTES:
        raise ConfigError(f"API key file is larger than {MAX_API_KEY_FILE_BYTES} bytes: {resolved}")
    try:
        key = raw.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError:
        raise ConfigError(f"API key file is not UTF-8: {resolved}") from None
    if not key:
        raise ConfigError(f"API key file is empty: {resolved}")
    return _check_api_key(key, f"API key file {resolved}")


def _layered(
    flags: Mapping[str, object], env: Mapping[str, str], config: Mapping[str, object]
) -> tuple[Settings, str | None]:
    """The model and settings from flags, environment, local config and defaults, in that order of precedence."""

    layered: dict[str, str] = dict(LOCAL_DEFAULTS)
    for key, env_key in _ENV_FOR_CONFIG.items():
        if key in config:
            layered[env_key] = str(config[key])
    for env_key in (*_ENV_FOR_CONFIG.values(), _PER_SLOT_MODEL_ENV):
        if env_key in env:
            layered[env_key] = env[env_key]

    settings = resolve_settings({name: flags.get(name) for name in SETTING_FLAGS}, layered)

    model_flag = flags.get("model")
    model_sources = (model_flag, layered.get(_PER_SLOT_MODEL_ENV), layered.get("LOOPKEEPER_MODEL"))
    model = None
    if any(isinstance(value, str) and value.strip() for value in model_sources):
        model = resolve_model(REVIEW_SLOT, model_flag if isinstance(model_flag, str) else None, layered)
    return settings, model


def resolve_model_and_settings(
    flags: Mapping[str, object],
    env: Mapping[str, str],
    config_path: Path,
    work_tree: Path,
) -> tuple[Settings, str | None]:
    """The model and settings ``local-review`` would use, without reading any API key. Missing model is ``None``."""
    config = load_local_config(reject_inside_work_tree(config_path, work_tree, "local config"))
    return _layered(flags, env, config)


def resolve_local_settings(
    flags: Mapping[str, object],
    env: Mapping[str, str],
    config_path: Path,
    work_tree: Path,
) -> LocalSettings:
    """Resolve settings, model and API key. Missing model or key is ``None``."""
    config_resolved = reject_inside_work_tree(config_path, work_tree, "local config")
    config = load_local_config(config_resolved)
    settings, model = _layered(flags, env, config)

    api_key: str | None = None
    source: str | None = None
    key_file_flag = flags.get("api_key_file")
    if isinstance(key_file_flag, str) and key_file_flag:
        api_key, source = _read_api_key_file(Path(key_file_flag), work_tree), "--api-key-file"
    elif env.get("LOOPKEEPER_API_KEY", "").strip():
        api_key, source = _check_api_key(env["LOOPKEEPER_API_KEY"].strip(), "LOOPKEEPER_API_KEY"), "LOOPKEEPER_API_KEY"
    elif "api_key_file" in config:
        # A relative path is relative to the config file, not to the current directory.
        configured = Path(str(config["api_key_file"])).expanduser()
        if not configured.is_absolute():
            configured = config_resolved.parent / configured
        api_key = _read_api_key_file(configured, work_tree)
        source = "local config api_key_file"
    return LocalSettings(
        settings=settings,
        model=model,
        api_key=api_key,
        api_key_source=source,
        pricing=_resolve_pricing(config, env),
    )
