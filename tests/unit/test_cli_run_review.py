"""run_review: explicit model configuration, unchanged `loopkeeper review` behavior."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import pytest

from loopkeeper.artifacts import read_resource_text
from loopkeeper.attestation import sign_caller_attestation
from loopkeeper.cli import ModelConfiguration, main, run_review
from loopkeeper.model_binding import resolve_settings
from loopkeeper.transport import ModelResponse

SECRET = bytes(range(32))
REVIEW_TEXT = 'ok\n\n<!-- loopkeeper-verdict: {"schema":2,"verdict":"CLEAN","findings":[]} -->'


def _stage(tmp_path: Path, max_output_bytes: int = 50000) -> tuple[Path, Path]:
    trusted = tmp_path / "trusted"
    untrusted = tmp_path / "untrusted"
    trusted.mkdir()
    untrusted.mkdir()
    (trusted / "review-policy.md").write_text(read_resource_text("local/review-policy.md"), encoding="utf-8")
    (untrusted / "metadata.json").write_text("{}\n", encoding="utf-8")
    (untrusted / "diff.patch").write_text("diff --git a/app.py b/app.py\n+safe\n", encoding="utf-8")
    manifest = {
        "manifest": 1,
        "kind": "review",
        "trust": {"mode": "caller-attested", "repo": "owner/name", "head_sha": "a" * 40, "trusted_revision": "b" * 40},
        "trusted": {"policy": "review-policy.md", "contract": None, "context_files": []},
        "untrusted": {"metadata": "metadata.json", "diff": "diff.patch"},
        "limits": {"max_input_bytes": 120000, "max_output_bytes": max_output_bytes},
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(sign_caller_attestation(manifest, "k1", SECRET)), encoding="utf-8")
    key_file = tmp_path / "keys.json"
    key_file.write_text(json.dumps({"schema": 1, "keys": {"k1": base64.b64encode(SECRET).decode()}}), encoding="utf-8")
    os.chmod(key_file, 0o600)
    return manifest_path, key_file


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def _fake(request, config, opener=None):
        seen.append((request, config))
        return ModelResponse(text=REVIEW_TEXT, raw_bytes=b"raw", truncated=False, request_id=None)

    monkeypatch.setattr("loopkeeper.transport.request_model", _fake)
    return seen


def test_run_review_uses_explicit_configuration_without_environment(tmp_path, monkeypatch, calls):
    for key in ("LOOPKEEPER_API_KEY", "LOOPKEEPER_MODEL", "LOOPKEEPER_TRUST_KEY_FILE"):
        monkeypatch.delenv(key, raising=False)
    manifest_path, key_file = _stage(tmp_path)
    before = dict(os.environ)
    settings = resolve_settings({"max_output_bytes": 30000}, {})
    code = run_review(
        manifest_path=manifest_path,
        trusted_root=tmp_path / "trusted",
        untrusted_root=tmp_path / "untrusted",
        output_dir=tmp_path / "out",
        key_file=key_file,
        model_config=ModelConfiguration(model="test-model", settings=settings, api_key="explicit-key"),
    )
    assert code == 0
    assert dict(os.environ) == before
    request, config = calls[0]
    assert config.api_key == "explicit-key"
    assert request.model == "test-model"
    assert request.max_output_bytes == 30000
    assert (tmp_path / "out" / "review.md").exists()
    assert (tmp_path / "out" / "trailer.json").exists()


def test_model_configuration_repr_hides_api_key():
    settings = resolve_settings({}, {})
    assert "explicit-key" not in repr(ModelConfiguration(model="m", settings=settings, api_key="explicit-key"))


def test_review_command_keeps_env_output_limit_above_manifest_limit(tmp_path, monkeypatch, calls):
    """Spec 4.6: the signed-limit rule is local-review only; `review` is unchanged."""
    manifest_path, key_file = _stage(tmp_path, max_output_bytes=50000)
    monkeypatch.setenv("LOOPKEEPER_MODEL", "test-model")
    monkeypatch.setenv("LOOPKEEPER_API_KEY", "env-key")
    monkeypatch.setenv("LOOPKEEPER_MAX_OUTPUT_TOKENS", "32000")
    monkeypatch.setenv("LOOPKEEPER_MAX_OUTPUT_BYTES", "60000")
    code = main(
        [
            "review",
            "--manifest", str(manifest_path),
            "--trusted-root", str(tmp_path / "trusted"),
            "--untrusted-root", str(tmp_path / "untrusted"),
            "--output-dir", str(tmp_path / "out"),
            "--trust-key-file", str(key_file),
        ]
    )
    assert code == 0
    request, config = calls[0]
    assert request.max_output_bytes == 60000
    assert config.api_key == "env-key"
