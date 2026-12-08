"""local.credentials: precedence, strict config, API key files, no .env, no env mutation."""

from __future__ import annotations

import json
import os

import pytest

from loopkeeper.errors import ConfigError
from loopkeeper.local.credentials import resolve_local_settings


def _config(tmp_path, **values):
    path = tmp_path / "cfg" / "local.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"schema": 1, **values}), encoding="utf-8")
    return path


def _key_file(tmp_path, name="api-key", mode=0o600, text="file-key\n"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    os.chmod(path, mode)
    return path


def test_defaults_when_nothing_is_set(tmp_path, repo):
    local = resolve_local_settings({}, {}, tmp_path / "missing.json", repo)
    assert local.model is None and local.api_key is None
    assert local.settings.max_output_tokens == 32000
    assert local.settings.max_output_bytes == 50000
    assert local.settings.max_input_bytes == 120000


def test_flag_beats_env_beats_config(tmp_path, repo):
    cfg = _config(tmp_path, model="config-model", max_output_bytes=20000, request_timeout=700)
    env = {"LOOPKEEPER_MODEL": "env-model", "LOOPKEEPER_MAX_OUTPUT_BYTES": "30000"}
    local = resolve_local_settings({"max_output_bytes": 40000}, env, cfg, repo)
    assert local.settings.max_output_bytes == 40000
    assert local.model == "env-model"
    assert local.settings.request_timeout == 700
    assert resolve_local_settings({"model": "flag-model"}, env, cfg, repo).model == "flag-model"
    assert resolve_local_settings({}, {}, cfg, repo).model == "config-model"


@pytest.mark.parametrize(
    "content, message",
    [
        ('{"schema": 1, "api_key": "x"}', "unknown keys"),
        ('{"schema": 1, "model": "a", "model": "b"}', "corrupt"),
        ('{"model": "a"}', '"schema": 1'),
        ('{"schema": 1, "max_output_bytes": "big"}', "must be an integer"),
        ('{"schema": 1, "api_base_url": "ftp://example.invalid"}', "URL"),
    ],
)
def test_bad_config_fails(tmp_path, repo, content, message):
    path = tmp_path / "local.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        resolve_local_settings({}, {}, path, repo)


def test_api_key_precedence_flag_env_config(tmp_path, repo):
    flag_file = _key_file(tmp_path, "flag-key", text="flag-key")
    cfg_file = _key_file(tmp_path, "cfg-key", text="cfg-key")
    cfg = _config(tmp_path, api_key_file=str(cfg_file))
    env = {"LOOPKEEPER_API_KEY": "env-key"}
    assert resolve_local_settings({"api_key_file": str(flag_file)}, env, cfg, repo).api_key == "flag-key"
    assert resolve_local_settings({}, env, cfg, repo).api_key == "env-key"
    local = resolve_local_settings({}, {}, cfg, repo)
    assert local.api_key == "cfg-key" and local.api_key_source == "local config api_key_file"
    assert "cfg-key" not in repr(local)


def test_api_key_file_must_be_private(tmp_path, repo):
    loose = _key_file(tmp_path, mode=0o644)
    with pytest.raises(ConfigError, match="chmod 600"):
        resolve_local_settings({"api_key_file": str(loose)}, {}, tmp_path / "none.json", repo)


def test_api_key_file_inside_work_tree_is_refused(tmp_path, repo):
    inside = _key_file(repo, "key.txt")
    with pytest.raises(ConfigError, match="outside the reviewed work tree"):
        resolve_local_settings({"api_key_file": str(inside)}, {}, tmp_path / "none.json", repo)


def test_repo_dotenv_is_never_read(tmp_path, repo):
    (repo / ".env").write_text("LOOPKEEPER_API_KEY=from-dotenv\nLOOPKEEPER_MODEL=dotenv-model\n", encoding="utf-8")
    local = resolve_local_settings({}, {}, tmp_path / "none.json", repo)
    assert local.api_key is None and local.model is None


def test_os_environ_is_not_mutated(tmp_path, repo):
    before = dict(os.environ)
    resolve_local_settings({"model": "m"}, {"LOOPKEEPER_API_KEY": "k"}, tmp_path / "none.json", repo)
    assert dict(os.environ) == before
