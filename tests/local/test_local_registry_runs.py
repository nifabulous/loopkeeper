"""local.registry, local.runs, and the `repos` command."""

from __future__ import annotations

import json

import pytest

from loopkeeper.cli import main
from loopkeeper.errors import ConfigError
from loopkeeper.local.registry import load_registry, parse_repo_slug, register, resolve_repo
from loopkeeper.local.runs import RUN_FIELDS, create_run_dir, list_runs, redact_error, write_run_record

from .conftest import git


def test_parse_repo_slug_matches_js_reference(tmp_path):
    root = tmp_path / "player-stat-app"
    assert parse_repo_slug("https://github.com/nifabulous/player-stat-app.git", root) == "nifabulous/player-stat-app"
    assert parse_repo_slug("git@github.com:nifabulous/player-stat-app.git", root) == "nifabulous/player-stat-app"
    assert parse_repo_slug("", root) == "local/player-stat-app"
    assert parse_repo_slug(None, tmp_path / "my repo!") == "local/my-repo"


def test_worktrees_share_repo_id(repo, tmp_path):
    other = tmp_path / "wt"
    git(repo, "worktree", "add", str(other), "main")
    assert resolve_repo(repo).repo_id == resolve_repo(other).repo_id
    assert resolve_repo(other / ".github").root == other.resolve()


def test_bare_repository_is_refused(tmp_path):
    bare = tmp_path / "bare.git"
    git(tmp_path, "init", "--bare", str(bare))
    with pytest.raises(ConfigError, match="bare"):
        resolve_repo(bare)


def test_register_keeps_added_at_and_updates_path(repo, tmp_path):
    state = tmp_path / "state"
    info = resolve_repo(repo)
    first = register(state, info)
    second = register(state, info)
    assert first == second
    assert load_registry(state)[info.repo_id]["slug"] == "local/repo"


def test_corrupt_registry_raises_with_path(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "registry.json").write_text('{"schema": 1, "repos": {"zz": {}}}', encoding="utf-8")
    with pytest.raises(ConfigError, match="registry is corrupt"):
        load_registry(state)


def test_repos_cli_add_list_remove(repo, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(tmp_path / "state"))
    assert main(["repos", "add", "--repo", str(repo)]) == 0
    repo_id = capsys.readouterr().out.split()[0]
    assert main(["repos", "list", "--json"]) == 0
    assert repo_id in json.loads(capsys.readouterr().out)
    assert main(["repos", "remove", repo_id]) == 0
    assert main(["repos", "remove", repo_id]) == 2


def _record(run_id: str, **overrides) -> dict:
    record = {name: None for name in RUN_FIELDS}
    record.update(schema=1, run_id=run_id, changed_files=[], diff_truncated=False, valid=False, counts={})
    record.update(overrides)
    return record


def test_run_record_needs_every_field(tmp_path):
    run_id, run_dir = create_run_dir(tmp_path / "state", "0123456789abcdef")
    record = _record(run_id)
    del record["error"]
    with pytest.raises(ValueError, match="missing"):
        write_run_record(run_dir, record)


def test_list_runs_skips_incomplete_and_rejects_corrupt(tmp_path):
    state = tmp_path / "state"
    repo_id = "0123456789abcdef"
    done_id, done_dir = create_run_dir(state, repo_id)
    write_run_record(done_dir, _record(done_id))
    create_run_dir(state, repo_id)  # crashed before run.json: ignored
    assert [r["run_id"] for r in list_runs(state, repo_id)] == [done_id]
    bad_id, bad_dir = create_run_dir(state, repo_id)
    (bad_dir / "run.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(ConfigError, match="run record is corrupt"):
        list_runs(state, repo_id)


def test_redact_error_removes_secret_and_caps_bytes():
    text = redact_error("failed with sk-secret " + "é" * 600, ["sk-secret", None])
    assert "sk-secret" not in text
    assert len(text.encode("utf-8")) <= 512
