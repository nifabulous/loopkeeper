"""`loopkeeper init`: set up a repository without touching its history (PRD 3.1 FR-07, spec 8)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from loopkeeper.artifacts import read_resource_text
from loopkeeper.cli import main
from loopkeeper.local.registry import load_registry, resolve_repo

from .conftest import git

POLICY = ".github/codex/review-policy.md"
CONTEXT = ".github/codex/context-files.txt"


def _state(home: Path) -> Path:
    return home / ".local" / "state" / "loopkeeper"


def _plain_repo(tmp_path: Path, name: str = "plain") -> Path:
    root = tmp_path / name
    root.mkdir()
    git(root, "init", "-q", "--initial-branch=main")
    git(root, "commit", "-q", "--allow-empty", "-m", "base")
    return root


def _init(root: Path, capsys, *extra: str) -> dict:
    capsys.readouterr()
    assert main(["init", "--repo", str(root), "--json", *extra]) == 0
    return json.loads(capsys.readouterr().out)


def _actions(result: dict) -> dict[str, str]:
    return {f"{step['item']}:{step['detail'] if step['item'] == 'file' else ''}": step["action"] for step in result["steps"]}


def _snapshot(root: Path) -> tuple[str, str, str]:
    """HEAD, the branch and the index: what init must never change."""
    return (
        git(root, "rev-parse", "HEAD").strip(),
        git(root, "rev-parse", "--abbrev-ref", "HEAD").strip(),
        git(root, "diff", "--cached", "--name-only"),
    )


# --- what init does --------------------------------------------------------------


def test_init_creates_the_starter_files_installs_the_hook_and_registers(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    before = _snapshot(root)
    result = _init(root, capsys)
    assert _actions(result) == {f"file:{POLICY}": "create", f"file:{CONTEXT}": "create", "hook:": "install", "registry:": "register"}
    assert (root / POLICY).read_text(encoding="utf-8") == read_resource_text("local/review-policy.md")
    assert (root / CONTEXT).read_text(encoding="utf-8") == read_resource_text("local/context-files.txt")
    assert (root / ".git" / "hooks" / "pre-push").read_text(encoding="utf-8") == read_resource_text("local/pre-push.sh")
    assert resolve_repo(root).repo_id in load_registry(_state(isolated_env))
    assert _snapshot(root) == before  # nothing committed, staged, switched or pushed
    assert git(root, "status", "--porcelain").strip() == "?? .github/"


def test_the_starter_context_list_names_no_file(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    _init(root, capsys)
    lines = [line for line in (root / CONTEXT).read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines and all(line.startswith("#") for line in lines)  # comment-only: no project path is assumed


def test_init_says_what_is_left_and_that_the_files_must_be_merged(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    capsys.readouterr()
    assert main(["init", "--repo", str(root)]) == 0
    out = capsys.readouterr().out
    assert "Nothing was committed, staged or pushed." in out
    assert "Still to do:" in out and "merge it into the base branch" in out
    assert "LOOPKEEPER_MODEL" in out  # credentials are not set up either
    assert "protection: waiting-for-merge" in out


def test_init_reports_the_same_left_to_do_as_json(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    result = _init(root, capsys)
    assert result["dry_run"] is False and result["protection"] == "waiting-for-merge"
    assert {item["item"] for item in result["left"]} >= {"policy", "credentials"}


def test_init_then_commit_then_status_is_active(tmp_path, isolated_env, model_env, capsys):
    root = _plain_repo(tmp_path)
    _init(root, capsys)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "set up loopkeeper")  # the user's own commit: init never makes one
    capsys.readouterr()
    assert main(["status", "--repo", str(root), "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["protection"] == "active"
    assert {item["item"]: item["status"] for item in status["items"]}["credentials"] == "ok"


# --- what init leaves alone --------------------------------------------------------


def test_init_never_overwrites_an_existing_starter_file(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    (root / ".github" / "codex").mkdir(parents=True)
    (root / POLICY).write_text("# My own policy\n", encoding="utf-8")
    result = _init(root, capsys)
    assert _actions(result)[f"file:{POLICY}"] == "present" and _actions(result)[f"file:{CONTEXT}"] == "create"
    assert (root / POLICY).read_text(encoding="utf-8") == "# My own policy\n"


def test_init_twice_changes_nothing_the_second_time(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    _init(root, capsys)
    hook = root / ".git" / "hooks" / "pre-push"
    before = (hook.read_bytes(), hook.stat().st_mtime_ns, (root / POLICY).read_bytes())
    second = _init(root, capsys)
    assert set(_actions(second).values()) == {"present", "registered"}
    assert (hook.read_bytes(), hook.stat().st_mtime_ns, (root / POLICY).read_bytes()) == before


def test_init_leaves_a_custom_hook_as_it_is_and_says_how_to_chain_it(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    hook = root / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
    result = _init(root, capsys)
    step = next(step for step in result["steps"] if step["item"] == "hook")
    assert step["action"] == "preserve" and 'loopkeeper hooks pre-push "$@"' in step["detail"]
    assert hook.read_text(encoding="utf-8") == "#!/bin/sh\necho mine\n"
    assert (root / POLICY).exists()  # the rest of the setup still happened


def test_init_never_follows_or_replaces_a_symlinked_hook(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    shared = tmp_path / "shared-hook"
    shared.write_text("#!/bin/sh\necho shared\n", encoding="utf-8")
    hook = root / ".git" / "hooks" / "pre-push"
    hook.symlink_to(shared)
    result = _init(root, capsys)
    step = next(step for step in result["steps"] if step["item"] == "hook")
    assert step["action"] == "preserve" and "is a symlink; it is never followed or replaced" in step["detail"]
    assert hook.is_symlink() and shared.read_text(encoding="utf-8") == "#!/bin/sh\necho shared\n"


def test_init_never_overwrites_a_managed_hook_that_has_changes_of_its_own(tmp_path, isolated_env, capsys):
    # The two marker lines make a hook "managed", but a developer may have added checks below them.
    root = _plain_repo(tmp_path)
    hook = root / ".git" / "hooks" / "pre-push"
    edited = '#!/usr/bin/env bash\n# loopkeeper-managed-pre-push\necho "MY OWN CHECK"\nexec loopkeeper hooks pre-push "$@"\n'
    hook.write_text(edited, encoding="utf-8")
    hook.chmod(0o755)
    step = next(step for step in _init(root, capsys)["steps"] if step["item"] == "hook")
    assert step["action"] == "preserve" and "changes of its own" in step["detail"] and "hooks install" in step["detail"]
    assert hook.read_text(encoding="utf-8") == edited


@pytest.mark.parametrize(
    "command",
    [
        '/usr/bin/env loopkeeper hooks pre-push "$@"',
        'uvx loopkeeper hooks pre-push "$@"',
        'exec python3 -m loopkeeper hooks pre-push "$@"',
    ],
)
def test_init_treats_a_wrapped_invocation_as_already_running_loopkeeper(tmp_path, isolated_env, capsys, command):
    root = _plain_repo(tmp_path)
    hook = root / ".git" / "hooks" / "pre-push"
    hook.write_text(f"#!/bin/sh\n{command}\n", encoding="utf-8")
    hook.chmod(0o755)
    step = next(step for step in _init(root, capsys)["steps"] if step["item"] == "hook")
    assert step["action"] == "present" and "already runs" in step["detail"]


def test_no_hook_skips_the_hook_only(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    result = _init(root, capsys, "--no-hook")
    assert _actions(result)["hook:"] == "skip"
    assert not (root / ".git" / "hooks" / "pre-push").exists() and (root / POLICY).exists()


def test_a_hooks_path_set_only_globally_is_not_written_to(tmp_path, isolated_env, monkeypatch, capsys):
    root = _plain_repo(tmp_path)
    global_config = tmp_path / "gitconfig"
    global_config.write_text(f"[core]\n\thooksPath = {tmp_path / 'shared-hooks'}\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    result = _init(root, capsys)
    step = next(step for step in result["steps"] if step["item"] == "hook")
    assert step["action"] == "unavailable" and "--allow-global-hooks" in step["detail"]
    assert not (tmp_path / "shared-hooks").exists()


def test_init_treats_a_hook_that_already_runs_loopkeeper_as_present(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    hook = root / ".git" / "hooks" / "pre-push"
    hook.write_text('#!/bin/sh\necho mine\nexec loopkeeper hooks pre-push "$@"\n', encoding="utf-8")
    hook.chmod(0o755)
    before = hook.read_text(encoding="utf-8")
    step = next(step for step in _init(root, capsys)["steps"] if step["item"] == "hook")
    assert step["action"] == "present" and "already runs" in step["detail"]  # nothing to preserve, nothing to fix
    assert hook.read_text(encoding="utf-8") == before


def test_init_makes_a_managed_hook_without_the_executable_bit_executable(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    _init(root, capsys)
    hook = root / ".git" / "hooks" / "pre-push"
    hook.chmod(0o644)
    step = next(step for step in _init(root, capsys)["steps"] if step["item"] == "hook")
    assert step["action"] == "update" and "not executable" in step["detail"]
    assert os.access(hook, os.X_OK)


def test_init_says_the_push_that_adds_the_policy_needs_the_bypass(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    capsys.readouterr()
    assert main(["init", "--repo", str(root)]) == 0
    assert "SKIP_LOOPKEEPER_PRE_PUSH=1" in capsys.readouterr().out


def test_init_does_not_recreate_a_tracked_file_that_is_missing_from_the_working_tree(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    (root / ".github" / "codex").mkdir(parents=True)
    (root / POLICY).write_text("# Mine\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "policy")
    (root / POLICY).unlink()
    step = next(step for step in _init(root, capsys)["steps"] if step["detail"].startswith(POLICY))
    assert step["action"] == "present" and f"git checkout -- {POLICY}" in step["detail"]
    assert not (root / POLICY).exists()
    assert git(root, "status", "--porcelain").splitlines() == [" D .github/codex/review-policy.md", "?? .github/codex/context-files.txt"]


def test_a_file_another_init_created_first_is_present_not_an_error(tmp_path, isolated_env, monkeypatch, capsys):
    from loopkeeper.local import setup

    root = _plain_repo(tmp_path)
    info = resolve_repo(root)
    plan = setup.plan_init(info, {"HOME": str(isolated_env)}, hook=False)
    (root / ".github" / "codex").mkdir(parents=True)
    (root / POLICY).write_text("# Won the race\n", encoding="utf-8")
    done = setup.apply_init(info, {"HOME": str(isolated_env)}, plan)
    assert next(step for step in done.steps if step.detail == POLICY).action == "present"
    assert (root / POLICY).read_text(encoding="utf-8") == "# Won the race\n"
    with pytest.raises(FileExistsError):
        setup._create_starter(root, POLICY, "local/review-policy.md")  # the exclusive create is what makes that safe


def test_init_refuses_when_github_is_a_file_with_a_message(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    (root / ".github").write_text("not a folder\n", encoding="utf-8")
    capsys.readouterr()
    assert main(["init", "--repo", str(root)]) == 2
    assert "init: cannot create" in capsys.readouterr().err


def test_an_unwritable_hooks_folder_does_not_stop_the_rest_of_the_setup(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    hooks = root / ".git" / "hooks"
    hooks.chmod(0o500)
    try:
        if os.access(hooks, os.W_OK):
            pytest.skip("running with privileges that ignore directory modes")
        result = _init(root, capsys)
    finally:
        hooks.chmod(0o755)
    step = next(step for step in result["steps"] if step["item"] == "hook")
    assert step["action"] == "preserve" and "could not be written" in step["detail"]
    assert (root / POLICY).exists() and resolve_repo(root).repo_id in load_registry(_state(isolated_env))


# --- dry run -------------------------------------------------------------------------


def test_a_dry_run_writes_nothing_at_all(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    result = _init(root, capsys, "--dry-run")
    assert result["dry_run"] is True and _actions(result)[f"file:{POLICY}"] == "create"
    assert not (root / ".github").exists() and not (root / ".git" / "hooks" / "pre-push").exists()
    assert not _state(isolated_env).exists()  # not even the state folder: nothing is registered
    capsys.readouterr()
    assert main(["init", "--repo", str(root), "--dry-run"]) == 0
    assert "dry run: nothing was written." in capsys.readouterr().out


# --- refusals --------------------------------------------------------------------------


def test_init_refuses_a_directory_that_is_not_a_work_tree(tmp_path, capsys):
    assert main(["init", "--repo", str(tmp_path)]) == 2
    bare = tmp_path / "bare.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    assert main(["init", "--repo", str(bare)]) == 2


def test_init_does_not_write_through_a_symlinked_github_folder(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (root / ".github").symlink_to(elsewhere)
    capsys.readouterr()
    assert main(["init", "--repo", str(root)]) == 2
    assert list(elsewhere.iterdir()) == []
    assert "refusing to write through a symlinked folder" in capsys.readouterr().err


def test_init_refuses_a_state_folder_inside_the_repository_before_writing(tmp_path, isolated_env, monkeypatch, capsys):
    root = _plain_repo(tmp_path)
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(root / ".state"))
    assert main(["init", "--repo", str(root)]) == 2
    assert not (root / ".github").exists() and not (root / ".git" / "hooks" / "pre-push").exists()


def test_init_stops_on_a_corrupt_registry_before_writing(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    _state(isolated_env).mkdir(parents=True)
    (_state(isolated_env) / "registry.json").write_text("{broken", encoding="utf-8")
    assert main(["init", "--repo", str(root)]) == 2
    assert not (root / ".github").exists()


@pytest.mark.parametrize("flag", ["--no-hook", "--dry-run"])
def test_init_never_changes_history_whatever_the_flags(tmp_path, isolated_env, capsys, flag):
    root = _plain_repo(tmp_path)
    before = _snapshot(root)
    _init(root, capsys, flag)
    assert _snapshot(root) == before and git(root, "stash", "list") == ""


def test_a_dry_run_reports_an_existing_starter_file_as_present(tmp_path, isolated_env, capsys):
    root = _plain_repo(tmp_path)
    (root / ".github" / "codex").mkdir(parents=True)
    (root / POLICY).write_text("# Mine\n", encoding="utf-8")
    result = _init(root, capsys, "--dry-run")
    assert _actions(result)[f"file:{POLICY}"] == "present" and _actions(result)[f"file:{CONTEXT}"] == "create"


def test_a_dry_run_makes_the_same_refusals_as_a_real_run(tmp_path, isolated_env, monkeypatch, capsys):
    inside = _plain_repo(tmp_path, "inside")
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(inside / ".state"))
    assert main(["init", "--repo", str(inside), "--dry-run"]) == 2
    monkeypatch.delenv("LOOPKEEPER_STATE_DIR")
    linked = _plain_repo(tmp_path, "linked")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (linked / ".github").symlink_to(elsewhere)
    assert main(["init", "--repo", str(linked), "--dry-run"]) == 2
