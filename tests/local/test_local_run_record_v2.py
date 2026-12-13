"""Run record version 2: the review configuration in every new record, and version 1 left alone (PRD 3.1 FR-03)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from loopkeeper.cli import main
from loopkeeper.errors import ConfigError, TransportError
from loopkeeper.local.config_identity import config_record
from loopkeeper.local.registry import resolve_repo
from loopkeeper.local.runs import RUN_FIELDS, RUN_SCHEMA, list_runs, read_run_record, runs_root, write_run_record
from loopkeeper.model_binding import Settings

from .conftest import CLEAN_REVIEW, P1_REVIEW, SECRET_API_KEY, git

SETTINGS = Settings(max_output_tokens=32_000, max_output_bytes=50_000)


def _state(home: Path) -> Path:
    return home / ".local" / "state" / "loopkeeper"


def _runs(repo: Path, home: Path) -> list[dict]:
    return list_runs(_state(home), resolve_repo(repo).repo_id)


def _run_json(repo: Path, home: Path, index: int = -1) -> Path:
    return runs_root(_state(home), resolve_repo(repo).repo_id) / _runs(repo, home)[index]["run_id"] / "run.json"


def _review(repo: Path, fake_model, text: str = CLEAN_REVIEW, *extra: str, expect: int = 0) -> None:
    fake_model.text = text
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main", *extra]) == expect


def _commit(repo: Path, content: str) -> None:
    (repo / "app.py").write_text(content, encoding="utf-8")
    git(repo, "commit", "-qam", "edit app")


def _as_version_1(path: Path) -> None:
    record = json.loads(path.read_text(encoding="utf-8"))
    record.pop("config")
    record.pop("usage", None)
    record.pop("cost_usd_micros", None)
    record["schema"] = 1
    path.write_text(json.dumps(record), encoding="utf-8")


# --- new records ---------------------------------------------------------------


def test_a_new_record_is_version_2_with_the_review_configuration(repo, model_env, fake_model, isolated_env):
    _review(repo, fake_model)
    [run] = _runs(repo, isolated_env)
    assert run["schema"] == RUN_SCHEMA == 5
    assert run["config"] == config_record("test-model", SETTINGS)
    assert SECRET_API_KEY not in _run_json(repo, isolated_env).read_text(encoding="utf-8")


def test_a_failed_review_records_its_configuration_too(repo, model_env, fake_model, isolated_env):
    fake_model.error = TransportError("connection refused")
    _review(repo, fake_model, expect=3)
    [run] = _runs(repo, isolated_env)
    assert run["status"] == "error" and run["config"]["model"] == "test-model"


def test_the_dry_run_reports_the_fingerprint_a_review_would_record(repo, model_env, fake_model, capsys, isolated_env):
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main", "--dry-run"]) == 0
    reported = json.loads(capsys.readouterr().out)["config_fingerprint"]
    _review(repo, fake_model)
    assert _runs(repo, isolated_env)[-1]["config"]["fingerprint"] == reported


def test_url_user_info_is_in_neither_the_record_nor_the_error_text(repo, model_env, fake_model, isolated_env, monkeypatch, capsys):
    monkeypatch.setenv("LOOPKEEPER_API_BASE_URL", "https://someuser:tok3n-value@example.com/v1/responses")
    fake_model.error = TransportError("cannot reach https://someuser:tok3n-value@example.com/v1/responses")
    capsys.readouterr()
    _review(repo, fake_model, expect=3)
    text = _run_json(repo, isolated_env).read_text(encoding="utf-8")
    assert "tok3n-value" not in text and "someuser" not in text
    assert json.loads(text)["config"]["api_url"] == "https://example.com/v1/responses"
    assert "tok3n-value" not in capsys.readouterr().err


def test_url_user_info_is_redacted_from_a_configuration_error_too(repo, model_env, isolated_env, monkeypatch, capsys):
    monkeypatch.setenv("LOOPKEEPER_API_BASE_URL", "http://someuser:tok3n-value@example.com/v1/responses")  # http, not loopback
    capsys.readouterr()
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) == 2
    assert "tok3n-value" not in capsys.readouterr().err


def test_an_invalid_url_port_fails_before_any_run_directory_exists(repo, model_env, isolated_env, monkeypatch, capsys):
    monkeypatch.setenv("LOOPKEEPER_API_BASE_URL", "https://example.com:99999/v1/responses")
    capsys.readouterr()
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) == 2
    assert "invalid port" in capsys.readouterr().err
    assert _runs(repo, isolated_env) == []
    assert not any(runs_root(_state(isolated_env), resolve_repo(repo).repo_id).glob("*"))


def _write_local_config(home: Path, **values) -> None:
    config = home / ".config" / "loopkeeper"
    config.mkdir(parents=True, exist_ok=True)
    (config / "local.json").write_text(json.dumps({"schema": 1, **values}), encoding="utf-8")


def test_user_info_of_a_url_only_the_config_file_holds_is_never_printed_or_stored(
    repo, model_env, fake_model, isolated_env, capsys
):
    _write_local_config(isolated_env, api_base_url="https://someuser:tok3n-value@example.com/v1/responses")
    fake_model.error = TransportError("cannot reach https://someuser:tok3n-value@example.com/v1/responses")
    capsys.readouterr()
    _review(repo, fake_model, expect=3)
    assert "tok3n-value" not in capsys.readouterr().err
    assert "tok3n-value" not in _run_json(repo, isolated_env).read_text(encoding="utf-8")


def test_user_info_is_redacted_when_the_config_file_url_is_rejected(repo, model_env, isolated_env, capsys):
    _write_local_config(isolated_env, api_base_url="http://someuser:tok3n-value@example.com/v1/responses")  # not loopback
    capsys.readouterr()
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) == 2
    assert "tok3n-value" not in capsys.readouterr().err


# --- reading -------------------------------------------------------------------


def test_a_version_1_record_is_readable_and_never_rewritten(repo, model_env, fake_model, isolated_env):
    _review(repo, fake_model)
    path = _run_json(repo, isolated_env)
    _as_version_1(path)
    before = path.read_bytes()
    assert read_run_record(path)["schema"] == 1 and "config" not in read_run_record(path)
    _commit(repo, "print('v3')\n")
    _review(repo, fake_model)
    assert path.read_bytes() == before
    assert [run["schema"] for run in _runs(repo, isolated_env)] == [1, 5]


def test_version_1_fixtures_can_still_be_written_and_listed(tmp_path):
    state = tmp_path / "state"
    from loopkeeper.local.runs import create_run_dir

    run_id, run_dir = create_run_dir(state, "0123456789abcdef")
    record = {name: None for name in RUN_FIELDS}
    record.update(schema=1, run_id=run_id, changed_files=[], counts={})
    write_run_record(run_dir, record)
    assert list_runs(state, "0123456789abcdef")[0]["schema"] == 1


def test_a_version_2_record_needs_its_config_to_be_written(tmp_path):
    from loopkeeper.local.runs import create_run_dir

    run_id, run_dir = create_run_dir(tmp_path / "state", "0123456789abcdef")
    record = {name: None for name in RUN_FIELDS}
    record.update(schema=2, run_id=run_id)
    with pytest.raises(ValueError, match="missing"):
        write_run_record(run_dir, record)
    with pytest.raises(ValueError, match="config does not have exactly"):
        write_run_record(run_dir, {**record, "schema": 3, "config": {}})


def test_a_version_2_record_with_a_config_that_could_not_be_read_back_is_not_written(tmp_path):
    from loopkeeper.local.runs import create_run_dir

    run_id, run_dir = create_run_dir(tmp_path / "state", "0123456789abcdef")
    record = {name: None for name in RUN_FIELDS}
    record.update(schema=2, run_id=run_id, changed_files=[], counts={}, config={**config_record("m", SETTINGS), "model": "other"})
    with pytest.raises(ValueError, match="fingerprint does not match"):
        write_run_record(run_dir, record)
    assert not (run_dir / "run.json").exists()


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda r: r.update(schema=6), "unsupported run record version 6"),
        (lambda r: r.update(schema=0), "unsupported run record version 0"),
        (lambda r: r.update(schema=-1), "unsupported run record version -1"),
        (lambda r: (r.pop("config"), r.update(schema=True)), "run record is corrupt"),
        (lambda r: r.update(schema=True), "run record is corrupt"),
        (lambda r: r.update(schema="2"), "run record is corrupt"),
        (lambda r: r.pop("config"), "run record is corrupt"),
        (lambda r: r.update(extra="field"), "run record is corrupt"),
        (lambda r: r["config"].update(model="another-model"), "fingerprint does not match"),
        (lambda r: r["config"].update(api_url="https://user:pw@example.com/v1"), "user info"),
        (lambda r: r.update(config=None), "run record is corrupt"),
    ],
)
def test_an_invalid_or_unsupported_record_is_an_explicit_error_naming_its_file(
    repo, model_env, fake_model, isolated_env, mutate, message
):
    _review(repo, fake_model)
    path = _run_json(repo, isolated_env)
    record = json.loads(path.read_text(encoding="utf-8"))
    mutate(record)
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ConfigError, match=message) as excinfo:
        list_runs(_state(isolated_env), resolve_repo(repo).repo_id)
    assert str(path) in str(excinfo.value)


# --- history is not split by the configuration ----------------------------------


def _rounds(repo: Path, capsys) -> dict:
    capsys.readouterr()
    assert main(["local-history", "--repo", str(repo), "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def test_version_1_records_and_a_change_of_model_do_not_restart_the_history(
    repo, model_env, fake_model, isolated_env, monkeypatch, capsys
):
    _review(repo, fake_model, P1_REVIEW)  # version 2, model "test-model"
    _as_version_1(_run_json(repo, isolated_env))  # as if an older Loopkeeper had recorded it
    _commit(repo, "print('v3')\n")
    monkeypatch.setenv("LOOPKEEPER_MODEL", "another-model")
    _review(repo, fake_model, CLEAN_REVIEW)
    result = _rounds(repo, capsys)
    assert len(result["history"]["rounds"]) == 2 and result["segment"]["excluded_runs"] == 0
    assert [run["config"]["model"] for run in _runs(repo, isolated_env)[1:]] == ["another-model"]
    # the P1 of the version 1 review is still held: the later review dropped it, so the decision asks a human
    capsys.readouterr()
    assert main(["local-arbitrate", "--repo", str(repo), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["decision"]["recommendation"] != "MERGE-CLEAN"


# --- the early, best-effort read of the config file ----------------------------


def test_the_early_config_read_does_not_follow_a_symlink_or_block_on_a_fifo(isolated_env, tmp_path):
    import os
    import signal

    from loopkeeper.local.config_identity import config_file_url_secrets

    config = isolated_env / ".config" / "loopkeeper"
    config.mkdir(parents=True)
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"api_base_url": "https://u:tok3n-value@example.com/v1"}), encoding="utf-8")
    (config / "local.json").symlink_to(target)
    env = {"HOME": str(isolated_env)}
    assert config_file_url_secrets(env) == ()  # the real loader refuses a symlink, so the early read does too
    (config / "local.json").unlink()
    os.mkfifo(config / "local.json")
    signal.signal(signal.SIGALRM, lambda *args: (_ for _ in ()).throw(TimeoutError("blocked on the FIFO")))
    signal.alarm(5)
    try:
        assert config_file_url_secrets(env) == ()
    finally:
        signal.alarm(0)


def test_the_early_config_read_has_a_size_bound(isolated_env):
    from loopkeeper.local.paths import MAX_JSON_BYTES
    from loopkeeper.local.config_identity import config_file_url_secrets

    config = isolated_env / ".config" / "loopkeeper"
    config.mkdir(parents=True)
    padding = "x" * (MAX_JSON_BYTES + 10)
    (config / "local.json").write_text(
        json.dumps({"api_base_url": "https://u:tok3n-value@example.com/v1", "pad": padding}), encoding="utf-8"
    )
    assert config_file_url_secrets({"HOME": str(isolated_env)}) == ()
