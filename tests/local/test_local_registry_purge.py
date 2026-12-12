"""Explicit repository purge is scoped, confirmed, and recoverable."""

from __future__ import annotations

import pytest

from loopkeeper.cli import main
from loopkeeper.errors import ConfigError
from loopkeeper.local.locks import review_lock
from loopkeeper.local.registry import load_registry, remove_repo
from loopkeeper.local.runs import create_run_dir


def test_remove_purge_requires_both_flags_and_keeps_state_on_rejection(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    assert main(["repos", "add", "--repo", str(repo)]) == 0
    repo_id = capsys.readouterr().out.split()[0]
    create_run_dir(state, repo_id)

    assert main(["repos", "remove", repo_id, "--purge"]) == 2
    assert "--yes" in capsys.readouterr().err
    assert repo_id in load_registry(state)
    assert (state / "repos" / repo_id).exists()

    assert main(["repos", "remove", repo_id, "--yes"]) == 2
    assert "--purge" in capsys.readouterr().err
    assert repo_id in load_registry(state)


def test_remove_purge_unregisters_and_deletes_only_selected_repository(
    repo, isolated_env, tmp_path, monkeypatch, capsys
):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    other = tmp_path / "other"
    other.mkdir()
    from .conftest import git

    git(other, "init", "--initial-branch=main")
    git(other, "commit", "--allow-empty", "-m", "base")

    assert main(["repos", "add", "--repo", str(repo)]) == 0
    first_id = capsys.readouterr().out.split()[0]
    assert main(["repos", "add", "--repo", str(other)]) == 0
    second_id = capsys.readouterr().out.split()[0]
    create_run_dir(state, first_id)
    other_run = create_run_dir(state, second_id)[1]
    (other_run / "keep.txt").write_text("keep\n", encoding="utf-8")

    assert main(["repos", "remove", first_id, "--purge", "--yes"]) == 0
    output = capsys.readouterr().out
    assert "purged 1 run(s)" in output and first_id in output
    assert first_id not in load_registry(state)
    assert not (state / "repos" / first_id).exists()
    assert second_id in load_registry(state)
    assert (state / "repos" / second_id / "runs").exists()
    assert list((state / "repos").glob(f".{first_id}.purge.*")) == []


def test_remove_purge_refuses_a_symlinked_repository_state(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    assert main(["repos", "add", "--repo", str(repo)]) == 0
    repo_id = capsys.readouterr().out.split()[0]
    repos_root = state / "repos"
    repos_root.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (repos_root / repo_id).symlink_to(outside, target_is_directory=True)

    assert main(["repos", "remove", repo_id, "--purge", "--yes"]) == 2
    assert "symlink" in capsys.readouterr().err
    assert repo_id in load_registry(state)
    assert outside.exists()


def test_remove_purge_rolls_back_state_rename_when_registry_write_fails(
    repo, isolated_env, tmp_path, monkeypatch, capsys
):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    assert main(["repos", "add", "--repo", str(repo)]) == 0
    repo_id = capsys.readouterr().out.split()[0]
    create_run_dir(state, repo_id)

    import loopkeeper.local.registry as registry

    def fail_save(_state, _repos):
        raise OSError("simulated registry failure")

    monkeypatch.setattr(registry, "_save_registry", fail_save)
    assert main(["repos", "remove", repo_id, "--purge", "--yes"]) == 1
    assert repo_id in load_registry(state)
    assert (state / "repos" / repo_id).exists()
    assert list((state / "repos").glob(f".{repo_id}.purge.*")) == []


def test_remove_purge_waits_for_an_active_review_lock(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    assert main(["repos", "add", "--repo", str(repo)]) == 0
    repo_id = capsys.readouterr().out.split()[0]
    create_run_dir(state, repo_id)

    with review_lock(state, repo_id, timeout=1):
        with pytest.raises(ConfigError, match="review lock is busy"):
            remove_repo(state, repo_id, purge=True, lock_timeout=0)

    assert repo_id in load_registry(state)
    assert (state / "repos" / repo_id).exists()


def test_remove_purge_rolls_back_when_tombstone_cleanup_fails(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    assert main(["repos", "add", "--repo", str(repo)]) == 0
    repo_id = capsys.readouterr().out.split()[0]
    create_run_dir(state, repo_id)

    import loopkeeper.local.registry as registry

    def fail_cleanup(_path):
        raise OSError("simulated cleanup failure")

    monkeypatch.setattr(registry.shutil, "rmtree", fail_cleanup)
    assert main(["repos", "remove", repo_id, "--purge", "--yes"]) == 1
    assert repo_id in load_registry(state)
    assert (state / "repos" / repo_id).exists()
    assert list((state / "repos").glob(f".{repo_id}.purge.*")) == []
