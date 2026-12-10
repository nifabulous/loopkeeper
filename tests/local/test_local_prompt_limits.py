"""A trusted policy the prompt would cut stops the review (PRD 3.1 FR-02)."""

from __future__ import annotations

from pathlib import Path

from loopkeeper.cli import main
from loopkeeper.local.registry import resolve_repo
from loopkeeper.local.runs import list_runs

from .conftest import CLEAN_REVIEW, git


def _state(home: Path) -> Path:
    return home / ".local" / "state" / "loopkeeper"


def _review(repo: Path, fake_model, text: str, *extra: str, expect: int = 0) -> None:
    fake_model.text = text
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main", *extra]) == expect


def _policy_over_the_prompt_limit(repo: Path) -> None:
    git(repo, "checkout", "-q", "main")
    policy = repo / ".github" / "codex" / "review-policy.md"
    policy.write_text(policy.read_text(encoding="utf-8") + "\n## Project rules\n\n" + "x" * 60_000 + "\n", encoding="utf-8")
    git(repo, "commit", "-qam", "a long policy section")
    git(repo, "checkout", "-q", "feature")
    git(repo, "rebase", "-q", "main")


def test_a_trusted_policy_section_over_the_prompt_limit_stops_the_review(
    repo, model_env, fake_model, isolated_env, capsys
):
    _policy_over_the_prompt_limit(repo)
    _review(repo, fake_model, CLEAN_REVIEW, expect=2)
    assert fake_model.calls == []
    assert "trusted policy" in capsys.readouterr().err
    [run] = list_runs(_state(isolated_env), resolve_repo(repo).repo_id)
    assert run["status"] == "error" and run["valid"] is False


def test_the_dry_run_refuses_a_policy_the_prompt_would_cut(repo, model_env, fake_model, capsys):
    _policy_over_the_prompt_limit(repo)
    capsys.readouterr()
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main", "--dry-run"]) == 2
    assert "section:Project rules" in capsys.readouterr().err


def test_a_policy_section_inside_the_prompt_limit_still_runs(repo, model_env, fake_model):
    git(repo, "checkout", "-q", "main")
    policy = repo / ".github" / "codex" / "review-policy.md"
    policy.write_text(policy.read_text(encoding="utf-8") + "\n## Project rules\n\n" + "x" * 49_000 + "\n", encoding="utf-8")
    git(repo, "commit", "-qam", "a long policy section")
    git(repo, "checkout", "-q", "feature")
    git(repo, "rebase", "-q", "main")
    _review(repo, fake_model, CLEAN_REVIEW)
    assert len(fake_model.calls) == 1
