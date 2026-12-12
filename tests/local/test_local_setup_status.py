"""`loopkeeper status`: the readiness checklist and whether pushes are actually gated (PRD 3.1 FR-07, spec 8)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from loopkeeper.cli import main
from loopkeeper.local.hooks import install_pre_push
from loopkeeper.local.registry import register, resolve_repo
from loopkeeper.local.runs import runs_root
from loopkeeper.local.setup import PROTECTIONS, Item, _protection
from loopkeeper.local.workspace import load_trust_key

from .conftest import CLEAN_REVIEW, SECRET_API_KEY, git


def _state(home: Path) -> Path:
    return home / ".local" / "state" / "loopkeeper"


def _status(repo: Path, capsys, *extra: str) -> dict:
    capsys.readouterr()
    assert main(["status", "--repo", str(repo), "--json", *extra]) == 0
    return json.loads(capsys.readouterr().out)


def _by_name(result: dict) -> dict[str, dict]:
    return {item["item"]: item for item in result["items"]}


def _plain_repo(tmp_path: Path, name: str = "plain") -> Path:
    root = tmp_path / name
    root.mkdir()
    git(root, "init", "-q", "--initial-branch=main")
    git(root, "commit", "-q", "--allow-empty", "-m", "base")
    return root


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --- the shape of the answer ---------------------------------------------------


def test_status_reports_every_item_and_the_revision_it_checked(repo, capsys):
    result = _status(repo, capsys)
    assert [item["item"] for item in result["items"]] == [
        "policy",
        "context_list",
        "context_entries",
        "hook",
        "trust_key",
        "state",
        "credentials",
        "registered",
        "last_run",
    ]
    assert result["base_ref"] == "refs/heads/main"
    assert result["head_sha"] == git(repo, "rev-parse", "HEAD").strip()
    assert result["trusted_revision"] == git(repo, "rev-parse", "main").strip()  # the merge base with main
    assert result["repo"] and result["root"] == str(repo.resolve())
    assert result["protection"] in PROTECTIONS


def test_the_plain_output_leads_with_protection_and_names_the_next_step(repo, capsys):
    capsys.readouterr()
    assert main(["status", "--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "protection: inactive" in out.splitlines()[1]
    assert "next: run `loopkeeper init` or `loopkeeper hooks install`" in out  # the hook is missing: say what to do


def test_a_directory_that_is_not_a_repository_is_an_error_that_says_so(tmp_path, capsys):
    capsys.readouterr()
    assert main(["status", "--repo", str(tmp_path)]) == 2
    assert "status: not a git work tree" in capsys.readouterr().err


# --- protection: installed tooling is not active protection --------------------


def test_a_merged_policy_without_a_hook_is_inactive_not_active(repo, capsys):
    result = _status(repo, capsys)
    assert _by_name(result)["policy"]["status"] == "ok"
    assert (result["protection"], _by_name(result)["hook"]["status"]) == ("inactive", "missing")


def test_a_merged_policy_with_the_managed_hook_is_active(repo, model_env, isolated_env, capsys):
    assert install_pre_push(repo).installed
    result = _status(repo, capsys)
    items = _by_name(result)
    assert result["protection"] == "active"
    assert items["policy"]["status"] == items["hook"]["status"] == items["context_entries"]["status"] == "ok"
    assert "managed hook installed" in items["hook"]["reason"]


def test_no_policy_anywhere_is_unprotected(tmp_path, capsys):
    root = _plain_repo(tmp_path)
    install_pre_push(root)
    result = _status(root, capsys)
    assert result["protection"] == "unprotected"
    assert _by_name(result)["policy"]["status"] == "missing"
    assert "loopkeeper init" in _by_name(result)["policy"]["hint"]


def test_a_policy_only_in_the_working_tree_is_waiting_for_merge(tmp_path, capsys):
    root = _plain_repo(tmp_path)
    install_pre_push(root)
    _write(root, ".github/codex/review-policy.md", "# Policy\n")
    result = _status(root, capsys)
    assert result["protection"] == "waiting-for-merge"
    policy = _by_name(result)["policy"]
    assert policy["status"] == "waiting-for-merge" and "merge base" in policy["hint"]


def test_a_policy_committed_on_the_branch_but_not_merged_is_waiting_for_merge(tmp_path, capsys):
    root = _plain_repo(tmp_path)
    git(root, "checkout", "-q", "-b", "feature")
    _write(root, ".github/codex/review-policy.md", "# Policy\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "add the policy on the branch only")
    result = _status(root, capsys)
    assert _by_name(result)["policy"]["status"] == "waiting-for-merge"
    assert result["protection"] == "waiting-for-merge"
    assert result["trusted_revision"] == git(root, "rev-parse", "main").strip()


# --- the trusted revision itself -------------------------------------------------


def test_no_base_branch_is_reported_not_guessed(tmp_path, capsys):
    root = tmp_path / "nobase"
    root.mkdir()
    git(root, "init", "-q", "--initial-branch=trunk")
    git(root, "commit", "-q", "--allow-empty", "-m", "base")
    result = _status(root, capsys)
    policy = _by_name(result)["policy"]
    assert policy["status"] == "missing" and "could not resolve a base revision" in policy["reason"]
    assert result["trusted_revision"] is None and result["protection"] == "unprotected"


def test_a_repository_without_commits_says_so(tmp_path, capsys):
    root = tmp_path / "empty"
    root.mkdir()
    git(root, "init", "-q", "--initial-branch=main")
    result = _status(root, capsys)
    assert result["head_sha"] is None and _by_name(result)["policy"]["status"] == "missing"


# --- context files -----------------------------------------------------------------


def test_a_listed_context_file_missing_at_the_merge_base_is_named(repo, capsys):
    (repo / ".github" / "codex" / "context-files.txt").write_text("# list\ndocs/arch.md\ndocs/gone.md\n", encoding="utf-8")
    git(repo, "checkout", "-q", "main")
    (repo / ".github" / "codex" / "context-files.txt").write_text("# list\ndocs/arch.md\ndocs/gone.md\n", encoding="utf-8")
    git(repo, "commit", "-qam", "list a file that does not exist")
    git(repo, "checkout", "-q", "feature")
    git(repo, "merge", "-q", "main")
    result = _status(repo, capsys)
    entries = _by_name(result)["context_entries"]
    assert entries["status"] == "missing" and "docs/gone.md" in entries["reason"] and "docs/arch.md" not in entries["reason"]
    assert result["protection"] == "inactive"


def test_a_context_file_only_in_the_working_tree_is_waiting_for_merge(repo, capsys):
    git(repo, "checkout", "-q", "main")
    (repo / ".github" / "codex" / "context-files.txt").write_text("# list\ndocs/arch.md\ndocs/new.md\n", encoding="utf-8")
    git(repo, "commit", "-qam", "list a file that is only on a branch")
    git(repo, "checkout", "-q", "feature")
    git(repo, "merge", "-q", "main")
    _write(repo, "docs/new.md", "new\n")
    entries = _by_name(_status(repo, capsys))["context_entries"]
    assert entries["status"] == "waiting-for-merge" and "docs/new.md" in entries["reason"]


def test_no_context_list_is_fine_it_is_optional(repo, capsys):
    git(repo, "checkout", "-q", "main")
    git(repo, "rm", "-q", ".github/codex/context-files.txt")
    git(repo, "commit", "-qm", "no context list")
    git(repo, "checkout", "-q", "feature")
    git(repo, "merge", "-q", "main")
    items = _by_name(_status(repo, capsys))
    assert items["context_list"]["status"] == items["context_entries"]["status"] == "ok"


# --- the hook ------------------------------------------------------------------------


def _hook_path(repo: Path) -> Path:
    return repo / ".git" / "hooks" / "pre-push"


def test_a_custom_hook_that_does_not_run_loopkeeper_is_not_protection(repo, capsys):
    _write_hook(repo, "#!/bin/sh\necho custom\n")
    result = _status(repo, capsys)
    hook = _by_name(result)["hook"]
    assert hook["status"] == "missing" and "does not run Loopkeeper" in hook["reason"]
    assert 'loopkeeper hooks pre-push "$@"' in hook["hint"] and result["protection"] == "inactive"


def _write_hook(repo: Path, text: str, mode: int = 0o755) -> None:
    _hook_path(repo).write_text(text, encoding="utf-8")
    _hook_path(repo).chmod(mode)


@pytest.mark.parametrize(
    "body",
    [
        'exec loopkeeper hooks pre-push "$@"',
        'loopkeeper hooks pre-push "$@" || exit 1',
        'if ! loopkeeper hooks pre-push "$@"; then\n  exit 1\nfi',
        'echo custom; /usr/local/bin/loopkeeper hooks pre-push "$@"',
        '/usr/bin/env loopkeeper hooks pre-push "$@"',
        'env LOOPKEEPER_DEBUG=1 loopkeeper hooks pre-push "$@"',
        'uvx loopkeeper hooks pre-push "$@"',
        'uv run loopkeeper hooks pre-push "$@"',
        'exec python3 -m loopkeeper hooks pre-push "$@"',
        'exec "$LOOPKEEPER_BIN" hooks pre-push "$@"',
        '"$LOOPKEEPER_BIN" hooks pre-push "$@"',
        '${LOOPKEEPER_BIN} hooks pre-push "$@"',
        '"/usr/local/bin/loopkeeper" hooks pre-push "$@"',
        "'/usr/local/bin/loopkeeper' hooks pre-push \"$@\"",
        '"$HOME/bin/loopkeeper" hooks pre-push "$@"',
    ],
)
def test_a_custom_hook_that_chains_to_loopkeeper_counts(repo, capsys, body):
    _write_hook(repo, f"#!/bin/sh\necho custom\n{body}\n")
    hook = _by_name(_status(repo, capsys))["hook"]
    assert hook["status"] == "ok" and "custom hook" in hook["reason"]


@pytest.mark.parametrize(
    "body",
    [
        "# TODO: loopkeeper hooks pre-push\nexit 0",
        "# exec loopkeeper hooks pre-push\nexit 0",
        "# if ! loopkeeper hooks pre-push; then exit 1; fi\nexit 0",
        'echo "loopkeeper hooks pre-push is disabled"\nexit 0',
        'echo "x; loopkeeper hooks pre-push"\nexit 0',
        "echo 'then loopkeeper hooks pre-push'\nexit 0",
        "printf 'loopkeeper hooks pre-push'\nexit 0",
        'echo "uvx loopkeeper hooks pre-push"\nexit 0',
        'echo "$LOOPKEEPER_BIN" hooks pre-push\nexit 0',
        # one quoted word is one command name: the shell runs a program called "loopkeeper hooks pre-push"
        '"loopkeeper hooks pre-push"\nexit 0',
        '"/usr/bin/loopkeeper hooks pre-push"\nexit 0',
        '"$LOOPKEEPER_BIN hooks pre-push"\nexit 0',
        "'$LOOPKEEPER_BIN hooks pre-push'\nexit 0",
        'exec "/usr/local/bin/loopkeeper hooks pre-push"\nexit 0',
        'exec "$HOME/bin/loopkeeper hooks pre-push"\nexit 0',
    ],
)
def test_a_hook_that_only_mentions_loopkeeper_is_not_protection(repo, capsys, body):
    _write_hook(repo, f"#!/bin/sh\n{body}\n")
    result = _status(repo, capsys)
    assert _by_name(result)["hook"]["status"] == "missing" and result["protection"] == "inactive"


@pytest.mark.parametrize(
    "body",
    [
        '"loopkeeper hooks pre-push"\nexit 0',
        '"$LOOPKEEPER_BIN hooks pre-push"\nexit 0',
        '"/usr/local/bin/loopkeeper hooks pre-push"\nexit 0',
    ],
)
def test_a_hook_that_quotes_the_full_loopkeeper_command_is_not_protection(repo, capsys, body):
    _write_hook(repo, f"#!/bin/sh\n{body}\n")
    result = _status(repo, capsys)
    assert _by_name(result)["hook"]["status"] == "missing" and result["protection"] == "inactive"


def test_a_hook_without_the_executable_bit_is_not_protection(repo, capsys):
    install_pre_push(repo)
    _hook_path(repo).chmod(0o644)  # git skips a hook that is not executable
    hook = _by_name(_status(repo, capsys))["hook"]
    assert hook["status"] == "missing" and "not executable" in hook["reason"] and "chmod +x" in hook["hint"]
    _hook_path(repo).chmod(0o755)
    assert _by_name(_status(repo, capsys))["hook"]["status"] == "ok"


def test_a_symlinked_hook_is_never_followed(repo, tmp_path, capsys):
    target = tmp_path / "elsewhere"
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    _hook_path(repo).symlink_to(target)
    hook = _by_name(_status(repo, capsys))["hook"]
    assert hook["status"] == "missing" and "is a symlink and is never followed" in hook["reason"]  # not the test name in the path


def test_disabled_hooks_are_reported(repo, capsys):
    git(repo, "config", "core.hooksPath", "/dev/null")
    hook = _by_name(_status(repo, capsys))["hook"]
    assert hook["status"] == "missing" and "disabled" in hook["reason"]


# --- local key, state, credentials, registration, last run ------------------------------


def test_a_missing_trust_key_is_fine_and_a_group_readable_one_is_not(repo, isolated_env, capsys):
    assert _by_name(_status(repo, capsys))["trust_key"]["status"] == "ok"
    key = isolated_env / ".config" / "loopkeeper" / "local-trust-keys.json"
    load_trust_key(key, create=True, repair_mode=True)
    assert "valid" in _by_name(_status(repo, capsys))["trust_key"]["reason"]
    key.chmod(0o644)
    item = _by_name(_status(repo, capsys))["trust_key"]
    assert item["status"] == "missing" and "chmod 600" in item["reason"]


def test_a_key_file_or_state_folder_inside_the_repository_is_refused(repo, monkeypatch, capsys):
    monkeypatch.setenv("LOOPKEEPER_TRUST_KEY_FILE", str(repo / "keys.json"))
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(repo / ".loopkeeper-state"))
    items = _by_name(_status(repo, capsys))
    assert items["trust_key"]["status"] == items["state"]["status"] == "missing"
    assert "outside the reviewed work tree" in items["state"]["reason"]


def test_an_unwritable_state_folder_is_reported(repo, tmp_path, monkeypatch, capsys):
    locked = tmp_path / "locked"
    locked.mkdir()
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(locked / "state"))
    locked.chmod(0o500)
    try:
        if os.access(locked, os.W_OK):
            pytest.skip("running with privileges that ignore directory modes")
        item = _by_name(_status(repo, capsys))["state"]
    finally:
        locked.chmod(0o700)
    assert item["status"] == "missing" and "not writable" in item["reason"]


def test_credentials_name_what_is_missing_and_never_show_the_key(repo, monkeypatch, capsys):
    assert "no model is bound" in _by_name(_status(repo, capsys))["credentials"]["reason"]
    monkeypatch.setenv("LOOPKEEPER_MODEL", "test-model")
    item = _by_name(_status(repo, capsys))["credentials"]
    assert item["status"] == "missing" and "no API key" in item["reason"] and "LOOPKEEPER_API_KEY" in item["hint"]
    monkeypatch.setenv("LOOPKEEPER_API_KEY", SECRET_API_KEY)
    capsys.readouterr()
    assert main(["status", "--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    assert SECRET_API_KEY not in out and "API key from LOOPKEEPER_API_KEY" in out and "model test-model" in out


def test_a_credentials_error_is_reported_without_the_url_user_info(repo, model_env, monkeypatch, capsys):
    monkeypatch.setenv("LOOPKEEPER_API_BASE_URL", "http://someuser:tok3n-value@example.com/v1/responses")  # http: refused
    capsys.readouterr()
    assert main(["status", "--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "tok3n-value" not in out and "credentials" in out and "must use https" in out


def test_a_working_endpoint_is_shown_without_its_url_user_info(repo, model_env, monkeypatch, capsys):
    monkeypatch.setenv("LOOPKEEPER_API_BASE_URL", "https://someuser:tok3n-value@Example.com:8443/v1/responses")
    plain = _status(repo, capsys)
    item = _by_name(plain)["credentials"]
    assert item["status"] == "ok" and "endpoint https://example.com:8443/v1/responses" in item["reason"]
    capsys.readouterr()
    assert main(["status", "--repo", str(repo)]) == 0
    for text in (json.dumps(plain), capsys.readouterr().out):
        assert "someuser" not in text and "tok3n-value" not in text


def test_a_policy_over_the_shared_budget_is_never_active_protection(repo, capsys):
    # No context list: the policy alone has to fit the review's input limit, or the review cannot read it.
    _write(repo, ".github/codex/review-policy.md", "x" * 120_001)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "oversized policy")
    git(repo, "branch", "-f", "main", "HEAD")
    install_pre_push(repo)
    result = _status(repo, capsys)
    policy = _by_name(result)["policy"]
    assert policy["status"] == "missing" and "larger than" in policy["reason"]
    assert result["protection"] != "active"


def test_registration_follows_init_or_repos_add(repo, isolated_env, capsys):
    item = _by_name(_status(repo, capsys))["registered"]
    assert item["status"] == "missing" and "loopkeeper init" in item["hint"]
    register(_state(isolated_env), resolve_repo(repo))
    assert _by_name(_status(repo, capsys))["registered"]["status"] == "ok"
    (_state(isolated_env) / "registry.json").write_text("{broken", encoding="utf-8")
    assert _by_name(_status(repo, capsys))["registered"]["status"] == "missing"


def test_the_last_run_is_informational_and_a_corrupt_one_is_named(repo, model_env, fake_model, isolated_env, capsys):
    assert _by_name(_status(repo, capsys))["last_run"]["reason"] == "no review has been recorded yet"
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) == 0
    item = _by_name(_status(repo, capsys))["last_run"]
    assert item["status"] == "info" and "verdict CLEAN" in item["reason"] and "model test-model" in item["reason"]
    run_dir = next(runs_root(_state(isolated_env), resolve_repo(repo).repo_id).iterdir())
    (run_dir / "run.json").write_text("{broken", encoding="utf-8")
    broken = _by_name(_status(repo, capsys))["last_run"]
    assert broken["status"] == "missing" and str(run_dir) in broken["reason"]


# --- what status says about the trusted revision, budget and robustness -----------------


def test_a_policy_committed_on_the_branch_says_pushes_are_refused_and_how_to_bootstrap(tmp_path, capsys):
    root = _plain_repo(tmp_path)
    install_pre_push(root)
    git(root, "checkout", "-q", "-b", "feature")
    _write(root, ".github/codex/review-policy.md", "# Policy\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "policy")
    result = _status(root, capsys)
    policy = _by_name(result)["policy"]
    assert "committed on this branch" in policy["reason"] and "SKIP_LOOPKEEPER_PRE_PUSH=1" in policy["hint"]
    assert result["protection"] == "waiting-for-merge" and "refused" in result["protection_reason"]
    working_tree_only = _plain_repo(tmp_path, "tree-only")
    install_pre_push(working_tree_only)
    _write(working_tree_only, ".github/codex/review-policy.md", "# Policy\n")
    later = _status(working_tree_only, capsys)
    assert "in the working tree" in _by_name(later)["policy"]["reason"]
    assert "lets every push through" in later["protection_reason"]


def test_the_policy_and_context_files_share_one_input_budget(repo, capsys):
    git(repo, "checkout", "-q", "main")
    _write(repo, ".github/codex/review-policy.md", "# Policy\n" + "p" * 60_000)
    _write(repo, ".github/codex/context-files.txt", "docs/a.md\ndocs/b.md\n")
    _write(repo, "docs/a.md", "a" * 40_000)
    _write(repo, "docs/b.md", "b" * 40_000)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a policy and two context files that do not fit together")
    git(repo, "checkout", "-q", "feature")
    git(repo, "merge", "-q", "main")
    install_pre_push(repo)
    result = _status(repo, capsys)
    entries = _by_name(result)["context_entries"]
    assert entries["status"] == "missing" and "bytes left" in entries["reason"]
    assert result["protection"] == "blocked"


def test_a_context_list_only_in_the_working_tree_does_not_block_anything(repo, capsys):
    git(repo, "checkout", "-q", "main")
    git(repo, "rm", "-q", ".github/codex/context-files.txt")
    git(repo, "commit", "-qm", "no list on the base")
    git(repo, "checkout", "-q", "feature")
    git(repo, "merge", "-q", "main")
    install_pre_push(repo)
    _write(repo, ".github/codex/context-files.txt", "# list\ndocs/arch.md\n")
    result = _status(repo, capsys)
    assert _by_name(result)["context_list"]["status"] == "waiting-for-merge"
    assert result["protection"] == "active"  # reviews run without the unmerged list


def test_a_merged_context_list_whose_file_is_only_in_the_working_tree_blocks_every_review(repo, capsys):
    git(repo, "checkout", "-q", "main")
    _write(repo, ".github/codex/context-files.txt", "# list\ndocs/arch.md\ndocs/new.md\n")
    git(repo, "commit", "-qam", "list a file that is not merged")
    git(repo, "checkout", "-q", "feature")
    git(repo, "merge", "-q", "main")
    install_pre_push(repo)
    _write(repo, "docs/new.md", "new\n")
    result = _status(repo, capsys)
    assert _by_name(result)["context_entries"]["status"] == "waiting-for-merge"
    assert result["protection"] == "blocked"


def test_a_folder_named_like_the_policy_is_not_a_policy(tmp_path, capsys):
    root = _plain_repo(tmp_path)
    (root / ".github" / "codex" / "review-policy.md").mkdir(parents=True)
    policy = _by_name(_status(root, capsys))["policy"]
    assert policy["status"] == "missing" and "not a regular file" in policy["reason"]


def test_a_repository_with_no_shared_history_with_the_base_says_so(tmp_path, capsys):
    root = _plain_repo(tmp_path)
    git(root, "checkout", "-q", "--orphan", "island")
    git(root, "commit", "-q", "--allow-empty", "-m", "unrelated")
    result = _status(root, capsys)
    assert "shares no history" in _by_name(result)["policy"]["reason"] and result["trusted_revision"] is None


def test_a_repository_without_commits_says_so_in_words(tmp_path, capsys):
    root = tmp_path / "empty2"
    root.mkdir()
    git(root, "init", "-q", "--initial-branch=main")
    assert "has no commits yet" in _by_name(_status(root, capsys))["policy"]["reason"]


def test_status_writes_nothing(repo, isolated_env, capsys):
    def snapshot() -> list[str]:
        return sorted(str(path.relative_to(isolated_env)) for path in isolated_env.rglob("*"))

    before = snapshot()
    _status(repo, capsys)
    assert snapshot() == before  # no key, no state folder, no registry
    assert git(repo, "status", "--porcelain").strip() == ""


def test_an_unreadable_registry_or_key_is_a_row_not_a_crash(repo, isolated_env, capsys):
    state = _state(isolated_env)
    state.mkdir(parents=True)
    registry = state / "registry.json"
    registry.write_text("{}", encoding="utf-8")
    key = isolated_env / ".config" / "loopkeeper" / "local-trust-keys.json"
    load_trust_key(key, create=True, repair_mode=True)
    registry.chmod(0)
    key.chmod(0)
    try:
        if os.access(registry, os.R_OK):
            pytest.skip("running with privileges that ignore file modes")
        items = _by_name(_status(repo, capsys))
    finally:
        registry.chmod(0o600)
        key.chmod(0o600)
    assert items["registered"]["status"] == "missing" and items["trust_key"]["status"] == "missing"


def test_a_url_with_a_bad_port_is_a_credentials_row_not_a_crash(repo, model_env, monkeypatch, capsys):
    monkeypatch.setenv("LOOPKEEPER_API_BASE_URL", "https://example.com:99999/v1/responses")
    item = _by_name(_status(repo, capsys))["credentials"]
    assert item["status"] == "missing" and "invalid port" in item["reason"]


def test_user_info_of_a_url_only_the_config_file_holds_is_not_shown(repo, model_env, isolated_env, capsys):
    config = isolated_env / ".config" / "loopkeeper"
    config.mkdir(parents=True)
    (config / "local.json").write_text(
        json.dumps({"schema": 1, "api_base_url": "http://someuser:tok3n-value@example.com/v1/responses"}), encoding="utf-8"
    )
    capsys.readouterr()
    assert main(["status", "--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "tok3n-value" not in out and "must use https" in out


# --- the protection word ---------------------------------------------------------------


def _items(**statuses: str) -> dict[str, Item]:
    names = ("policy", "context_list", "context_entries", "hook")
    return {name: Item(name, statuses.get(name, "ok"), "") for name in names}


@pytest.mark.parametrize(
    "statuses, expected",
    [
        ({}, "active"),
        ({"policy": "waiting-for-merge"}, "waiting-for-merge"),
        ({"policy": "missing"}, "unprotected"),
        ({"hook": "missing"}, "inactive"),
        ({"context_entries": "missing"}, "blocked"),
        ({"context_entries": "waiting-for-merge"}, "blocked"),  # the list is merged, its files are not
        ({"context_list": "waiting-for-merge", "context_entries": "waiting-for-merge"}, "active"),  # nothing merged lists them
        ({"policy": "missing", "hook": "missing"}, "unprotected"),
        ({"hook": "missing", "context_entries": "missing"}, "inactive"),
    ],
)
def test_protection_needs_a_merged_policy_and_a_hook(statuses, expected):
    assert _protection(_items(**statuses))[0] == expected


def test_a_policy_committed_on_the_branch_says_pushes_will_be_refused():
    items = _items(policy="waiting-for-merge")
    assert "refused" in _protection(items, on_branch=True)[1]
    assert "lets every push through" in _protection(items, on_branch=False)[1]
