"""`local-review --branch` and the branch the pre-push hook records (spec 5.9: history is per branch)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from loopkeeper.cli import main
from loopkeeper.local.hooks import PushRef, push_branch, run_pre_push
from loopkeeper.local.registry import resolve_repo
from loopkeeper.local.runs import list_runs

from .conftest import CLEAN_REVIEW, git

ZERO = "0" * 40


def _runs(repo: Path, home: Path) -> list[dict]:
    return list_runs(home / ".local" / "state" / "loopkeeper", resolve_repo(repo).repo_id)


def _sha(repo: Path, rev: str = "HEAD") -> str:
    return git(repo, "rev-parse", rev).strip()


def test_default_branch_is_the_checked_out_branch(repo, model_env, fake_model, isolated_env):
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 0
    assert _runs(repo, isolated_env)[0]["branch"] == "feature"


def test_branch_label_is_recorded_for_a_commit_sha(repo, model_env, fake_model, isolated_env):
    fake_model.text = CLEAN_REVIEW
    head = _sha(repo)
    git(repo, "checkout", "-q", "main")
    assert main(["local-review", "--repo", str(repo), "--committed", "--head", head, "--branch", "feature"]) == 0
    assert _runs(repo, isolated_env)[0]["branch"] == "feature"


@pytest.mark.parametrize("label", ["bad..name", "-lead", "has space", "ends.lock", ""])
def test_invalid_branch_label_is_a_config_error(repo, model_env, fake_model, capsys, label):
    assert main(["local-review", "--repo", str(repo), "--committed", f"--branch={label}"]) == 2
    assert "not a valid branch name" in capsys.readouterr().err
    assert fake_model.calls == []


@pytest.mark.parametrize(
    "local_ref, remote_ref, expected",
    [
        ("refs/heads/feature", "refs/heads/feature", "feature"),
        ("refs/heads/local-name", "refs/heads/remote-name", "local-name"),
        ("HEAD", "refs/heads/feature", "feature"),
        ("refs/tags/v1", "refs/tags/v1", None),
        ("refs/heads/", "refs/heads/x", "x"),
        ("refs/heads/-x", "refs/heads/-x", None),
    ],
)
def test_push_branch_prefers_the_local_branch(local_ref, remote_ref, expected):
    assert push_branch(PushRef(local_ref, "a" * 40, remote_ref, ZERO)) == expected


def test_dry_run_reports_the_branch_label(repo, model_env, capsys):
    capsys.readouterr()
    assert main(["local-review", "--repo", str(repo), "--committed", "--branch", "other-name", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["branch"] == "other-name"


def test_hook_review_records_the_pushed_branch(repo, model_env, fake_model, isolated_env):
    fake_model.text = CLEAN_REVIEW
    head = _sha(repo)
    git(repo, "checkout", "-q", "main")  # the pushed commit is not checked out
    stdin = f"refs/heads/feature {head} refs/heads/feature {ZERO}\n"
    assert run_pre_push(repo, stdin, os.environ, review=main) == 0
    [run] = _runs(repo, isolated_env)
    assert (run["trigger"], run["branch"], run["head_sha"]) == ("hook", "feature", head)
