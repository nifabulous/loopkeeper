"""`loopkeeper hooks install`: hooks directory selection and safe replacement (spec 7.10 to 7.15)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from loopkeeper.artifacts import read_resource_text
from loopkeeper.cli import main
from loopkeeper.local.hooks import MANAGED_MARKER, install_pre_push, is_managed_hook

from .conftest import git

SHIM = read_resource_text("local/pre-push.sh")


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_shim_carries_the_managed_marker():
    assert is_managed_hook(SHIM)
    assert 'exec loopkeeper hooks pre-push "$@"' in SHIM


@pytest.mark.parametrize(
    "text, managed",
    [
        (f"#!/usr/bin/env bash\n{MANAGED_MARKER}\nnode old.js\n", True),
        (f"#!/bin/sh\n# custom hook; see {MANAGED_MARKER} for the managed one\n", False),
        (f"#!/bin/sh\necho hi\n{MANAGED_MARKER}\n", False),
        (f"{MANAGED_MARKER}\n", False),
    ],
)
def test_managed_hook_is_recognized_only_by_its_second_line(text, managed):
    assert is_managed_hook(text) is managed


def test_not_a_git_work_tree(tmp_path, monkeypatch):
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    result = install_pre_push(plain)
    assert (result.installed, result.reason) == (False, "not a git work tree")


def test_installs_into_default_hooks_dir(repo):
    result = install_pre_push(repo / "docs")
    target = repo / ".git" / "hooks" / "pre-push"
    assert result.installed and result.target == str(target.resolve())
    assert target.read_text(encoding="utf-8") == SHIM
    assert _mode(target) == 0o755
    assert [p.name for p in target.parent.iterdir() if p.name.startswith(".pre-push")] == []


def test_relative_local_hooks_path_resolves_against_repo_root(repo):
    git(repo, "config", "core.hooksPath", ".githooks")
    result = install_pre_push(repo / "docs")
    assert result.installed and Path(result.target) == (repo / ".githooks" / "pre-push").resolve()


def test_tilde_hooks_path_is_expanded(repo, isolated_env):
    git(repo, "config", "core.hooksPath", "~/my-hooks")
    result = install_pre_push(repo)
    assert result.installed and Path(result.target) == isolated_env / "my-hooks" / "pre-push"


def test_custom_hook_preserved_unless_forced(repo):
    target = repo / ".git" / "hooks" / "pre-push"
    target.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")
    result = install_pre_push(repo)
    assert (result.installed, result.preserved) == (False, True)
    assert "--force" in result.reason
    assert "echo custom" in target.read_text(encoding="utf-8")
    forced = install_pre_push(repo, force=True)
    assert forced.installed and target.read_text(encoding="utf-8") == SHIM


def test_custom_hook_that_mentions_the_marker_is_preserved(repo):
    target = repo / ".git" / "hooks" / "pre-push"
    custom = f"#!/bin/sh\n# not ours; {MANAGED_MARKER} is the managed one\necho custom\n"
    target.write_text(custom, encoding="utf-8")
    result = install_pre_push(repo)
    assert (result.installed, result.preserved) == (False, True)
    assert target.read_text(encoding="utf-8") == custom


def test_previous_managed_hook_is_replaced_without_force(repo):
    target = repo / ".git" / "hooks" / "pre-push"
    target.write_text(f"#!/usr/bin/env bash\n{MANAGED_MARKER}\nnode scripts/old.js\n", encoding="utf-8")
    assert install_pre_push(repo).installed
    assert target.read_text(encoding="utf-8") == SHIM


@pytest.mark.parametrize("force", [False, True])
def test_symlinked_hook_is_refused_and_never_followed(repo, tmp_path, force):
    elsewhere = tmp_path / "elsewhere-hook"
    elsewhere.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
    target = repo / ".git" / "hooks" / "pre-push"
    target.symlink_to(elsewhere)
    result = install_pre_push(repo, force=force)
    assert (result.installed, result.preserved) == (False, True)
    assert "symlink" in result.reason
    assert target.is_symlink() and elsewhere.read_text(encoding="utf-8") == "#!/bin/sh\necho mine\n"


def test_hooks_path_that_is_a_file_is_refused(repo):
    (repo / "hooks-file").write_text("not a dir\n", encoding="utf-8")
    git(repo, "config", "core.hooksPath", "hooks-file")
    result = install_pre_push(repo)
    assert not result.installed and "not a directory" in result.reason


@pytest.mark.parametrize("sentinel", ["/dev/null", "NUL", "nul"])
def test_disabled_hooks_path_is_refused(repo, sentinel):
    git(repo, "config", "core.hooksPath", sentinel)
    result = install_pre_push(repo)
    assert not result.installed and "disabled" in result.reason


def test_global_hooks_path_needs_opt_in(repo, tmp_path, monkeypatch):
    global_hooks = tmp_path / "global-hooks"
    global_config = tmp_path / "gitconfig"
    global_config.write_text(f"[core]\n\thooksPath = {global_hooks}\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    skipped = install_pre_push(repo)
    assert not skipped.installed and "--allow-global-hooks" in skipped.reason
    assert not (global_hooks / "pre-push").exists()
    allowed = install_pre_push(repo, allow_global=True)
    assert allowed.installed and Path(allowed.target) == global_hooks / "pre-push"


def test_local_hooks_path_wins_over_global(repo, tmp_path, monkeypatch):
    global_config = tmp_path / "gitconfig"
    global_config.write_text(f"[core]\n\thooksPath = {tmp_path / 'global-hooks'}\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    git(repo, "config", "core.hooksPath", ".githooks")
    result = install_pre_push(repo)
    assert result.installed and Path(result.target) == (repo / ".githooks" / "pre-push").resolve()
    assert not (tmp_path / "global-hooks" / "pre-push").exists()


def test_worktree_scoped_hooks_path_counts_as_this_repository(repo):
    git(repo, "config", "extensions.worktreeConfig", "true")
    git(repo, "config", "--worktree", "core.hooksPath", ".wt-hooks")
    result = install_pre_push(repo)
    assert result.installed and Path(result.target) == (repo / ".wt-hooks" / "pre-push").resolve()


def test_included_hooks_path_counts_as_this_repository(repo, tmp_path):
    included = tmp_path / "included.gitconfig"
    included.write_text("[core]\n\thooksPath = .inc-hooks\n", encoding="utf-8")
    git(repo, "config", "include.path", str(included))
    result = install_pre_push(repo)
    assert result.installed and Path(result.target) == (repo / ".inc-hooks" / "pre-push").resolve()


def test_global_hooks_reason_names_the_scope(repo, tmp_path, monkeypatch):
    global_config = tmp_path / "gitconfig"
    global_config.write_text(f"[core]\n\thooksPath = {tmp_path / 'g'}\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    result = install_pre_push(repo)
    assert not result.installed and "set in global git config" in result.reason


def test_global_disabled_sentinel_wins_before_opt_in(repo, tmp_path, monkeypatch):
    global_config = tmp_path / "gitconfig"
    global_config.write_text("[core]\n\thooksPath = /dev/null\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    result = install_pre_push(repo, allow_global=True)
    assert not result.installed and "disabled" in result.reason


def test_linked_worktree_installs_into_shared_hooks_dir(repo, tmp_path):
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", str(linked), "main")
    result = install_pre_push(linked)
    assert result.installed and Path(result.target) == (repo / ".git" / "hooks" / "pre-push").resolve()


def test_cli_json_and_exit_codes(repo, capsys):
    assert main(["hooks", "install", "--repo", str(repo), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "installed": True,
        "target": str((repo / ".git" / "hooks" / "pre-push").resolve()),
        "preserved": False,
        "reason": None,
    }
    (repo / ".git" / "hooks" / "pre-push").write_text("#!/bin/sh\n", encoding="utf-8")
    assert main(["hooks", "install", "--repo", str(repo)]) == 2
    assert "existing custom pre-push hook preserved" in capsys.readouterr().err


def test_cli_reports_why_it_could_not_install(tmp_path, capsys):
    missing = tmp_path / "does-not-exist"
    assert main(["hooks", "install", "--repo", str(missing), "--json"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["installed"] is False and str(missing) in out["reason"]
    assert main(["hooks", "install", "--repo", str(missing)]) == 2
    assert "not installed" in capsys.readouterr().err


def test_cli_reports_unexpected_install_errors(repo, monkeypatch, capsys):
    def explode(*args, **kwargs):
        raise RuntimeError("symlink loop")

    monkeypatch.setattr("loopkeeper.local.hooks.install_pre_push", explode)
    assert main(["hooks", "install", "--repo", str(repo)]) == 2
    assert "RuntimeError: symlink loop" in capsys.readouterr().err
