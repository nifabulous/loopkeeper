"""The installed pre-push shim through a real `git push` (spec 7.1, 7.2, 7.4, 7.7, 7.9a, 7.9b).

A stub `loopkeeper` on PATH runs this checkout's code in a subprocess, where the
in-process fake model does not apply. The model API base URL therefore points at
an unroutable local port: a push that misses the cache fails closed with a
connection error instead of reaching a real API. Passing pushes rely on a run
recorded in-process with the fake model.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import loopkeeper
from loopkeeper.cli import main
from loopkeeper.local.hooks import install_pre_push

from .conftest import CLEAN_REVIEW, git

UNROUTABLE_API = "http://127.0.0.1:9"


def _tool_dirs() -> list[str]:
    """Directories holding git, bash and sh, so the hook runs with a minimal PATH."""
    dirs: list[str] = []
    for tool in ("git", "bash", "sh"):
        found = shutil.which(tool)
        assert found, f"{tool} is required for these tests"
        parent = str(Path(found).parent)
        if parent not in dirs:
            dirs.append(parent)
    return dirs


@pytest.fixture
def pushable(repo, tmp_path, monkeypatch):
    """`repo` with an `origin` bare remote, the shim installed, and a stub `loopkeeper` first on PATH."""
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    assert install_pre_push(repo).installed
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "loopkeeper"
    src = Path(loopkeeper.__file__).resolve().parents[1]
    stub.write_text(f'#!/bin/sh\nPYTHONPATH="{src}" exec "{sys.executable}" -m loopkeeper "$@"\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bin_dir), *_tool_dirs()]))
    monkeypatch.setenv("LOOPKEEPER_API_BASE_URL", UNROUTABLE_API)
    # Fail fast even if something listens there. local-review requires the timeout
    # to cover the output budget, so the token and byte limits are lowered with it.
    monkeypatch.setenv("LOOPKEEPER_MAX_OUTPUT_TOKENS", "200")
    monkeypatch.setenv("LOOPKEEPER_MAX_OUTPUT_BYTES", "800")
    monkeypatch.setenv("LOOPKEEPER_REQUEST_TIMEOUT", "5")
    return repo


def _git_push(repo: Path, *args: str, git_args: tuple[str, ...] = (), **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *git_args, "push", "origin", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, **env},
    )


def _record_clean_review(repo: Path, fake_model) -> None:
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "refs/heads/main"]) == 0


def test_real_push_to_main_is_blocked(pushable):
    result = _git_push(pushable, "main")
    assert result.returncode != 0
    assert "direct pushes to main are blocked" in result.stderr


def test_real_push_skip_env_bypasses_the_gate(pushable):
    assert _git_push(pushable, "main", SKIP_LOOPKEEPER_PRE_PUSH="1").returncode == 0


def test_real_feature_push_passes_on_a_cached_review(pushable, model_env, fake_model):
    _record_clean_review(pushable, fake_model)
    result = _git_push(pushable, "feature")
    assert result.returncode == 0, result.stderr
    assert "already passed" in result.stdout + result.stderr


def test_real_feature_push_without_a_review_is_blocked_without_reaching_an_api(pushable, model_env):
    result = _git_push(pushable, "feature")
    assert result.returncode != 0
    assert "did not record a passing result" in result.stderr
    assert "127.0.0.1" in result.stderr or "connect" in result.stderr.lower()


def test_real_push_fails_closed_when_loopkeeper_is_missing(pushable, monkeypatch):
    path = os.pathsep.join(_tool_dirs())
    if shutil.which("loopkeeper", path=path):
        pytest.skip("a loopkeeper executable sits next to git on this machine")
    monkeypatch.setenv("PATH", path)
    result = _git_push(pushable, "feature")
    assert result.returncode != 0
    assert "loopkeeper is not on PATH" in result.stderr


def test_real_push_from_linked_worktree_gates_the_worktree(pushable, tmp_path, model_env, fake_model):
    linked = tmp_path / "linked"
    git(pushable, "worktree", "add", "-q", "-b", "wt-branch", str(linked), "feature")
    (linked / "app.py").write_text("print('from worktree')\n", encoding="utf-8")
    git(linked, "commit", "-qam", "worktree change")
    _record_clean_review(linked, fake_model)
    result = _git_push(linked, "wt-branch")
    assert result.returncode == 0, result.stderr
    assert "already passed" in result.stdout + result.stderr


def test_real_multi_ref_push_blocks_on_the_unreviewed_ref(pushable, model_env, fake_model):
    _record_clean_review(pushable, fake_model)
    git(pushable, "branch", "second", "main")
    git(pushable, "checkout", "-q", "second")
    (pushable / "docs" / "arch.md").write_text("unreviewed change\n", encoding="utf-8")
    git(pushable, "commit", "-qam", "unreviewed")
    git(pushable, "checkout", "-q", "feature")
    result = _git_push(pushable, "feature", "second")
    assert result.returncode != 0
    assert "already passed" in result.stdout + result.stderr
    assert "did not record a passing result" in result.stderr
    assert git(pushable.parent / "remote.git", "branch", "--list") == ""


def test_real_push_with_git_dir_gates_that_repository(pushable, tmp_path, model_env):
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    git(decoy, "init", "-q")
    result = _git_push(decoy, "feature:f2", git_args=(f"--git-dir={pushable / '.git'}",))
    assert result.returncode != 0
    assert "not set up for Loopkeeper" not in result.stdout
    assert "did not record a passing result" in result.stderr
