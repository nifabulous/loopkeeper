"""Optional change intent is bounded, untrusted, and cache-significant."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from loopkeeper.errors import ConfigError, SecurityError
from loopkeeper.cli import main
from loopkeeper.local.intent import load_change_intent
from loopkeeper.local.config_identity import config_record
from loopkeeper.model_binding import Settings
from loopkeeper.policy import load_policy
from loopkeeper.prompt import UntrustedArtifacts, render_review_prompt
from loopkeeper.redaction import RedactionResult


def test_load_change_intent_is_bounded_and_hashes_raw_utf8(repo):
    path = repo / "change-intent.md"
    text = "Replace the copied review runner with the released package.\n"
    path.write_text(text, encoding="utf-8")
    intent = load_change_intent(repo, path)
    assert intent.text == text
    assert intent.source == "change-intent.md"
    assert intent.sha256 == hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_change_intent_rejects_outside_symlink_and_oversized_files(repo, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("outside\n", encoding="utf-8")
    with pytest.raises(SecurityError, match="inside"):
        load_change_intent(repo, outside)
    link = repo / "intent-link.md"
    link.symlink_to(outside)
    with pytest.raises(SecurityError, match="symlink"):
        load_change_intent(repo, link)
    large = repo / "large-intent.md"
    large.write_bytes(b"x" * 8_193)
    with pytest.raises(ConfigError, match="8,192"):
        load_change_intent(repo, large)


def test_change_intent_reads_only_one_byte_past_the_limit(repo, monkeypatch):
    path = repo / "large-intent.md"
    path.write_bytes(b"x" * 100_000)
    original_open = Path.open
    reads: list[int] = []

    class TrackingReader:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def read(self, size=-1):
            reads.append(size)
            return self.handle.read(size)

    def bounded_open(self, *args, **kwargs):
        return TrackingReader(original_open(self, *args, **kwargs))

    monkeypatch.setattr(Path, "open", bounded_open)
    with pytest.raises(ConfigError, match="8,192"):
        load_change_intent(repo, path)
    assert reads == [8_193]


def test_change_intent_is_an_untrusted_low_priority_prompt_block(repo):
    resources = Path(__file__).parents[2] / "src" / "loopkeeper" / "resources"
    policy = load_policy(resources / "local" / "review-policy.md", resources, _TrustedReader(resources))
    prompt = render_review_prompt(
        policy,
        RedactionResult("safe", ()),
        UntrustedArtifacts("metadata", "diff", None, None, intent="plain intent"),
    )
    assert "change-intent" in prompt.input_text
    assert "plain intent" in prompt.input_text


def test_intent_hash_changes_config_identity_without_storing_intent_text():
    settings = Settings(max_output_tokens=32_000, max_output_bytes=50_000)
    without = config_record("model-a", settings)
    with_intent = config_record("model-a", settings, intent_sha256="a" * 64)
    assert without["fingerprint"] != with_intent["fingerprint"]
    assert "intent text" not in str(with_intent)
    with pytest.raises(ValueError, match="hex digest"):
        config_record("model-a", settings, intent_sha256="z" * 64)


def test_local_review_binds_intent_into_prompt_and_run_config(repo, model_env, fake_model, isolated_env, tmp_path, capsys):
    intent_path = repo / "change-intent.md"
    intent_text = "The copied runner must be removed and the package command must be used.\n"
    intent_path.write_text(intent_text, encoding="utf-8")
    fake_model.text = '<!-- loopkeeper-verdict: {"schema":2,"verdict":"CLEAN","findings":[]} -->'
    assert main(
        [
            "local-review",
            "--repo",
            str(repo),
            "--committed",
            "--base",
            "main",
            "--intent",
            str(intent_path),
            "--json",
        ]
    ) == 0
    result = json.loads(capsys.readouterr().out)
    expected = hashlib.sha256(intent_text.encode("utf-8")).hexdigest()
    assert result["run"]["config"]["intent_sha256"] == expected
    assert "The copied runner" in fake_model.calls[0].request.input_text


class _TrustedReader:
    def __init__(self, root: Path):
        self.root = root

    def read_text(self, path: str, max_bytes: int) -> str:
        return (self.root / path).read_text(encoding="utf-8")
