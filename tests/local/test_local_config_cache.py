"""The pre-push hook reuses a passing review only when it was made with the current configuration (PRD 3.1 FR-03)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from loopkeeper.cli import main
from loopkeeper.local.config_identity import config_record, current_fingerprint
from loopkeeper.local.hooks import record_fingerprint, run_pre_push
from loopkeeper.local.registry import resolve_repo
from loopkeeper.local.runs import list_runs, runs_root

from loopkeeper.model_binding import Settings

from .conftest import CLEAN_REVIEW, P1_REVIEW, git

ZERO = "0" * 40


def _state(home: Path) -> Path:
    return home / ".local" / "state" / "loopkeeper"


def _push(repo: Path, capsys=None) -> int:
    sha = git(repo, "rev-parse", "HEAD").strip()
    stdin = f"refs/heads/feature {sha} refs/heads/feature {ZERO}\n"
    return run_pre_push(repo, stdin, dict(os.environ), review=main)


def _runs(repo: Path, home: Path) -> list[dict]:
    return list_runs(_state(home), resolve_repo(repo).repo_id)


def _run_json(repo: Path, home: Path, index: int = -1) -> Path:
    return runs_root(_state(home), resolve_repo(repo).repo_id) / _runs(repo, home)[index]["run_id"] / "run.json"


def test_a_passing_review_is_reused_with_the_same_configuration(repo, model_env, fake_model, isolated_env, capsys):
    fake_model.text = CLEAN_REVIEW
    assert _push(repo) == 0 and len(fake_model.calls) == 1
    capsys.readouterr()
    assert _push(repo) == 0
    assert len(fake_model.calls) == 1  # served from the record
    assert "already passed" in capsys.readouterr().out


def test_a_review_by_model_a_cannot_authorize_a_push_that_requires_model_b(
    repo, model_env, fake_model, isolated_env, monkeypatch, capsys
):
    fake_model.text = CLEAN_REVIEW
    assert _push(repo) == 0
    monkeypatch.setenv("LOOPKEEPER_MODEL", "model-b")
    capsys.readouterr()
    assert _push(repo) == 0
    assert len(fake_model.calls) == 2 and fake_model.calls[-1].request.model == "model-b"
    assert "another model or settings" in capsys.readouterr().out
    assert [run["config"]["model"] for run in _runs(repo, isolated_env)] == ["test-model", "model-b"]


def test_model_b_failing_blocks_even_though_model_a_passed(repo, model_env, fake_model, isolated_env, monkeypatch):
    fake_model.text = CLEAN_REVIEW
    assert _push(repo) == 0
    monkeypatch.setenv("LOOPKEEPER_MODEL", "model-b")
    fake_model.text = P1_REVIEW
    assert _push(repo) == 1


def test_changing_a_material_setting_invalidates_the_cached_review(repo, model_env, fake_model, isolated_env, monkeypatch):
    fake_model.text = CLEAN_REVIEW
    assert _push(repo) == 0
    monkeypatch.setenv("LOOPKEEPER_REASONING_EFFORT", "high")
    assert _push(repo) == 0 and len(fake_model.calls) == 2
    monkeypatch.setenv("LOOPKEEPER_MAX_OUTPUT_TOKENS", "16000")
    assert _push(repo) == 0 and len(fake_model.calls) == 3


def test_equivalent_settings_do_not_cause_a_cache_miss(repo, model_env, fake_model, isolated_env, monkeypatch):
    fake_model.text = CLEAN_REVIEW
    assert _push(repo) == 0
    monkeypatch.setenv("LOOPKEEPER_API_BASE_URL", "HTTPS://API.OPENAI.COM:443/v1/responses/")  # the default, spelled otherwise
    monkeypatch.setenv("LOOPKEEPER_REQUEST_TIMEOUT", "1200")  # does not change an answer
    assert _push(repo) == 0
    assert len(fake_model.calls) == 1


def test_a_version_1_record_never_satisfies_the_cache(repo, model_env, fake_model, isolated_env, capsys):
    fake_model.text = CLEAN_REVIEW
    assert _push(repo) == 0
    path = _run_json(repo, isolated_env)
    record = json.loads(path.read_text(encoding="utf-8"))
    record.pop("config")
    record.pop("usage", None)
    record.pop("cost_usd_micros", None)
    record["schema"] = 1
    path.write_text(json.dumps(record), encoding="utf-8")
    before = path.read_bytes()
    capsys.readouterr()
    assert _push(repo) == 0
    assert len(fake_model.calls) == 2  # the first push after an upgrade reviews the branch once
    assert "before this version recorded them" in capsys.readouterr().out
    assert path.read_bytes() == before  # the old record is left as it was
    assert _push(repo) == 0 and len(fake_model.calls) == 2  # and the new version 2 record is reused


def test_an_unknown_current_configuration_is_never_served_from_the_cache(repo, model_env, fake_model, isolated_env, monkeypatch):
    fake_model.text = CLEAN_REVIEW
    assert _push(repo) == 0
    monkeypatch.delenv("LOOPKEEPER_MODEL")  # no model bound: the review cannot run, and the cache cannot vouch for it
    assert _push(repo) == 1
    assert len(fake_model.calls) == 1


def test_an_unknown_configuration_does_not_match_a_version_1_record_either(repo, model_env, fake_model, isolated_env, monkeypatch):
    # Neither side has a fingerprint, and two unknowns are not a match.
    fake_model.text = CLEAN_REVIEW
    assert _push(repo) == 0
    path = _run_json(repo, isolated_env)
    record = json.loads(path.read_text(encoding="utf-8"))
    record.pop("config")
    record.pop("usage", None)
    record.pop("cost_usd_micros", None)
    record["schema"] = 1
    path.write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.delenv("LOOPKEEPER_MODEL")
    assert _push(repo) == 1
    assert len(fake_model.calls) == 1


def test_a_newer_failing_review_still_beats_an_older_passing_one_of_the_same_configuration(
    repo, model_env, fake_model, isolated_env
):
    fake_model.text = CLEAN_REVIEW
    assert _push(repo) == 0
    fake_model.text = P1_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) == 0  # a manual review, no gate
    assert _push(repo) == 1  # the newest review of the commit found a P1; the hook reviews again and still blocks


# --- the configuration the next review here would use --------------------------


def test_the_current_fingerprint_is_the_one_a_review_would_record(repo, monkeypatch):
    monkeypatch.setenv("LOOPKEEPER_MODEL", "model-a")
    assert current_fingerprint(dict(os.environ), repo) == config_record("model-a", Settings(max_output_tokens=32_000, max_output_bytes=50_000))["fingerprint"]


def test_no_model_or_a_bad_setting_gives_no_fingerprint(repo, monkeypatch):
    assert current_fingerprint(dict(os.environ), repo) is None  # no model bound
    monkeypatch.setenv("LOOPKEEPER_MODEL", "model-a")
    monkeypatch.setenv("LOOPKEEPER_REASONING_EFFORT", "extreme")
    assert current_fingerprint(dict(os.environ), repo) is None  # a configuration that does not resolve


def test_the_current_fingerprint_never_reads_the_api_key(repo, monkeypatch, isolated_env):
    monkeypatch.setenv("LOOPKEEPER_MODEL", "model-a")
    config = isolated_env / ".config" / "loopkeeper"
    config.mkdir(parents=True)
    (config / "local.json").write_text(json.dumps({"schema": 1, "api_key_file": "no-such-key-file"}), encoding="utf-8")
    assert current_fingerprint(dict(os.environ), repo) is not None


def test_only_a_version_2_record_has_a_fingerprint():
    assert record_fingerprint({"schema": 2, "config": {"fingerprint": "sha256:x"}}) == "sha256:x"
    assert record_fingerprint({"schema": 1, "config": {"fingerprint": "sha256:x"}}) is None  # a version 1 record has none
    assert record_fingerprint({"schema": 2}) is None


def test_settings_only_the_config_file_holds_are_compared_too(repo, model_env, fake_model, isolated_env, monkeypatch):
    config = isolated_env / ".config" / "loopkeeper"
    config.mkdir(parents=True)
    (config / "local.json").write_text(
        json.dumps(
            {"schema": 1, "model": "cfg-model", "api_base_url": "https://example.com/v1/responses", "reasoning_effort": "high"}
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("LOOPKEEPER_MODEL")
    fake_model.text = CLEAN_REVIEW
    assert _push(repo) == 0
    assert _runs(repo, isolated_env)[-1]["config"]["fingerprint"] == current_fingerprint(dict(os.environ), repo)
    assert _push(repo) == 0 and len(fake_model.calls) == 1  # served from the record
    config_text = (config / "local.json").read_text(encoding="utf-8")
    (config / "local.json").write_text(config_text.replace("cfg-model", "other-model"), encoding="utf-8")
    assert _push(repo) == 0 and len(fake_model.calls) == 2


def test_a_url_that_does_not_parse_gives_no_fingerprint_and_no_crash(repo, model_env, fake_model, monkeypatch):
    monkeypatch.setenv("LOOPKEEPER_API_BASE_URL", "https://[::1/v1")  # urlsplit raises a bare ValueError
    assert current_fingerprint(dict(os.environ), repo) is None
    assert _push(repo) == 1
    assert fake_model.calls == []


def test_the_other_configuration_message_is_not_printed_when_the_configuration_is_unknown(
    repo, model_env, fake_model, isolated_env, monkeypatch, capsys
):
    fake_model.text = CLEAN_REVIEW
    assert _push(repo) == 0
    monkeypatch.delenv("LOOPKEEPER_MODEL")  # unknown: nothing was compared, so nothing can be said about "another model"
    capsys.readouterr()
    assert _push(repo) == 1
    assert "another model or settings" not in capsys.readouterr().out
