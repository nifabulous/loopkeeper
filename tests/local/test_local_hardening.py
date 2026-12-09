"""Regression tests for the PR 2 review findings (gate, secrets, symlinks, races, git input)."""

from __future__ import annotations

import base64
import json
import os
import re
import stat
from pathlib import Path

import pytest

from loopkeeper.cli import main
from loopkeeper.errors import ConfigError, TrustError
from loopkeeper.local import workspace as workspace_mod
from loopkeeper.local.credentials import resolve_local_settings
from loopkeeper.local.paths import ensure_private_dir
from loopkeeper.local.registry import load_registry, register, resolve_repo
from loopkeeper.local.runs import create_run_dir, list_runs, new_run_id, write_run_record
from loopkeeper.local.workspace import load_trust_key, resolve_base

from .conftest import P1_REVIEW, SECRET_API_KEY, git


def _state(home: Path) -> Path:
    return home / ".local" / "state" / "loopkeeper"


def _only_run(home: Path, repo: Path) -> dict:
    runs = list_runs(_state(home), resolve_repo(repo).repo_id)
    assert len(runs) == 1
    return runs[0]


# --- 1. a malformed or missing trailer must fail an active gate -------------


@pytest.mark.parametrize(
    "text",
    [P1_REVIEW + "\ntrailing text after the trailer", "A review with no trailer at all."],
    ids=["trailing-text", "no-trailer"],
)
@pytest.mark.parametrize("flag", ["--fail-on-p1", "--fail-on-p2"])
def test_invalid_trailer_fails_active_gate(repo, model_env, fake_model, isolated_env, capsys, text, flag):
    fake_model.text = text
    assert main(["local-review", "--repo", str(repo), "--committed", flag]) == 5
    run = _only_run(isolated_env, repo)
    assert run["valid"] is False and run["exit_code"] == 5
    assert "no valid verdict trailer" in capsys.readouterr().err


def test_invalid_trailer_without_gate_still_exits_zero(repo, model_env, fake_model, isolated_env):
    fake_model.text = "A review with no trailer at all."
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 0
    assert _only_run(isolated_env, repo)["valid"] is False


# --- 2. the API key never reaches run.json or stderr -----------------------


def test_api_key_with_inner_newline_is_refused(repo, fake_model, monkeypatch, capsys):
    monkeypatch.setenv("LOOPKEEPER_MODEL", "test-model")
    monkeypatch.setenv("LOOPKEEPER_API_KEY", f"{SECRET_API_KEY}\nsecond-line")
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 2
    err = capsys.readouterr().err
    assert "whitespace or control characters" in err and SECRET_API_KEY not in err
    assert fake_model.calls == []


def test_api_key_file_with_two_lines_is_refused(repo, fake_model, tmp_path, monkeypatch, capsys):
    key_file = tmp_path / "api-key"
    key_file.write_text(f"{SECRET_API_KEY}\nold-key\n", encoding="utf-8")
    key_file.chmod(0o600)
    monkeypatch.setenv("LOOPKEEPER_MODEL", "test-model")
    assert main(["local-review", "--repo", str(repo), "--committed", "--api-key-file", str(key_file)]) == 2
    assert SECRET_API_KEY not in capsys.readouterr().err
    assert fake_model.calls == []


def test_unexpected_error_records_only_its_class(repo, model_env, fake_model, isolated_env, capsys):
    fake_model.error = ValueError("Invalid header value b'Bearer " + SECRET_API_KEY.replace("-", "\\x2d") + "'")
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 1
    run = _only_run(isolated_env, repo)
    assert run["error"] == "unexpected ValueError" and run["exit_code"] == 1
    err = capsys.readouterr().err
    assert "unexpected ValueError" in err and "Bearer" not in err


# --- 3. symlinked config, key and API key files are refused ----------------


def test_symlinked_local_config_is_refused(repo, model_env, isolated_env, tmp_path, capsys):
    real = tmp_path / "real-config.json"
    real.write_text('{"schema": 1}\n', encoding="utf-8")
    link = isolated_env / ".config" / "loopkeeper" / "local.json"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    assert main(["local-review", "--repo", str(repo), "--committed", "--dry-run"]) == 2
    assert "must not be a symlink" in capsys.readouterr().err


def test_symlinked_trust_key_is_refused_and_target_untouched(repo, model_env, fake_model, tmp_path, capsys):
    real = tmp_path / "real-key.json"
    real.write_text(json.dumps({"schema": 1, "keys": {"k": base64.b64encode(b"x" * 32).decode()}}), encoding="utf-8")
    real.chmod(0o644)
    link = tmp_path / "key-link.json"
    link.symlink_to(real)
    assert main(["local-review", "--repo", str(repo), "--committed", "--trust-key-file", str(link)]) == 2
    assert "must not be a symlink" in capsys.readouterr().err
    assert stat.S_IMODE(os.stat(real).st_mode) == 0o644
    assert fake_model.calls == []


def test_symlinked_api_key_file_is_refused(repo, tmp_path, monkeypatch, capsys):
    real = tmp_path / "real-api-key"
    real.write_text(SECRET_API_KEY, encoding="utf-8")
    real.chmod(0o600)
    link = tmp_path / "api-key-link"
    link.symlink_to(real)
    monkeypatch.setenv("LOOPKEEPER_MODEL", "test-model")
    assert main(["local-review", "--repo", str(repo), "--committed", "--api-key-file", str(link), "--dry-run"]) == 2
    assert "must not be a symlink" in capsys.readouterr().err


# --- 4. trust key creation is atomic and race safe -------------------------


def test_trust_key_creation_loses_race_cleanly(tmp_path, monkeypatch):
    path = tmp_path / "cfg" / "keys.json"
    winner = {"schema": 1, "keys": {"winner": base64.b64encode(b"w" * 32).decode()}}
    real_link = os.link

    def racing_link(src, dst, *args, **kwargs):
        Path(dst).write_text(json.dumps(winner), encoding="utf-8")
        os.chmod(dst, 0o600)
        return real_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(workspace_mod.os, "link", racing_link)
    key = load_trust_key(path, create=True, repair_mode=True)
    assert key is not None and key.key_id == "winner" and key.secret == b"w" * 32
    assert [p.name for p in path.parent.iterdir()] == ["keys.json"]


def test_trust_key_write_failure_leaves_no_file(tmp_path, monkeypatch):
    path = tmp_path / "cfg" / "keys.json"

    def failing_fsync(fd):
        raise OSError("disk full")

    monkeypatch.setattr(workspace_mod.os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="disk full"):
        load_trust_key(path, create=True, repair_mode=True)
    assert list(path.parent.iterdir()) == []


# --- 5. the author cannot hide content from the reviewed diff --------------


def test_gitattributes_cannot_hide_changes(repo, model_env, fake_model):
    (repo / ".gitattributes").write_text("*.py -diff\n", encoding="utf-8")
    (repo / "app.py").write_text("print('hidden payload')\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "hide")
    git(repo, "config", "diff.external", "/bin/false")
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 0
    sent = json.dumps(fake_model.calls[0].request.__dict__, default=str)
    assert "hidden payload" in sent


# --- 6. the trusted revision never comes from HEAD-relative refs -----------


@pytest.mark.parametrize("ref", ["HEAD", "HEAD~1", "HEAD^", "@", "@~2", "head"])
def test_head_relative_base_is_refused(repo, ref):
    with pytest.raises(ConfigError, match="relative to HEAD"):
        resolve_base(repo, ref)


def test_default_base_falls_back_to_master_not_head(repo):
    git(repo, "branch", "-m", "main", "master")
    assert resolve_base(repo, None).ref == "refs/heads/master"


def test_default_base_without_main_or_master_is_refused(repo):
    git(repo, "branch", "-m", "main", "trunk")
    with pytest.raises(ConfigError, match="pass --base"):
        resolve_base(repo, None)


# --- 7. trusted input errors are reported, not silent ----------------------


def _commit_on_main(repo: Path, rel: str, content: bytes) -> None:
    git(repo, "checkout", "-q", "main")
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"update {rel}")
    git(repo, "checkout", "-q", "feature")
    git(repo, "rebase", "-q", "main")


def test_non_utf8_context_list_is_config_error(repo, model_env, capsys):
    _commit_on_main(repo, ".github/codex/context-files.txt", b"docs/\xff.md\n")
    assert main(["local-review", "--repo", str(repo), "--committed", "--dry-run"]) == 2
    assert "context-files.txt is not UTF-8" in capsys.readouterr().err


def test_oversized_trusted_blob_is_refused_before_reading(repo, model_env, capsys):
    _commit_on_main(repo, "docs/arch.md", b"x" * 200_000)
    assert main(["local-review", "--repo", str(repo), "--committed", "--dry-run"]) == 2
    assert "docs/arch.md is larger than" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv, message",
    [
        (["repos", "remove", "nothex"], "not a repository ID"),
        (["repos", "remove", "0123456789abcdef"], "is not registered"),
    ],
)
def test_repos_errors_are_printed(argv, message, capsys):
    assert main(argv) == 2
    assert message in capsys.readouterr().err


def test_corrupt_registry_is_printed(isolated_env, capsys):
    state = _state(isolated_env)
    state.mkdir(parents=True)
    (state / "registry.json").write_text("{not json", encoding="utf-8")
    assert main(["repos", "list"]) == 2
    assert "registry is corrupt" in capsys.readouterr().err


# --- 8. directories: create private, never chmod existing ------------------


def test_ensure_private_dir_leaves_existing_dirs_alone(tmp_path):
    existing = tmp_path / "shared"
    existing.mkdir(mode=0o755)
    existing.chmod(0o755)
    ensure_private_dir(existing / "a" / "b")
    assert stat.S_IMODE(os.stat(existing).st_mode) == 0o755
    assert stat.S_IMODE(os.stat(existing / "a").st_mode) == 0o700
    assert stat.S_IMODE(os.stat(existing / "a" / "b").st_mode) == 0o700


def test_trust_key_does_not_chmod_existing_parent(tmp_path):
    parent = tmp_path / "somedir"
    parent.mkdir()
    parent.chmod(0o755)
    load_trust_key(parent / "k.json", create=True, repair_mode=True)
    assert stat.S_IMODE(os.stat(parent).st_mode) == 0o755


# --- 9. relative api_key_file resolves against the config file -------------


def test_relative_api_key_file_resolves_next_to_config(repo, tmp_path, monkeypatch):
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    (config_dir / "key").write_text(SECRET_API_KEY, encoding="utf-8")
    (config_dir / "key").chmod(0o600)
    config = config_dir / "local.json"
    config.write_text(json.dumps({"schema": 1, "api_key_file": "key"}), encoding="utf-8")
    monkeypatch.chdir(repo)
    settings = resolve_local_settings({}, {}, config, repo)
    assert settings.api_key == SECRET_API_KEY


# --- 10. git location variables from a hook do not redirect git ------------


def test_hook_git_environment_is_ignored(repo, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
    info = resolve_repo(repo / "docs")
    assert info.root == repo.resolve()
    assert resolve_base(repo, None).ref == "refs/heads/main"


# --- 11. run ordering and registry identity --------------------------------


def test_run_ids_sort_in_creation_order(isolated_env):
    state = _state(isolated_env)
    ids = []
    for _ in range(5):
        run_id, run_dir = create_run_dir(state, "0123456789abcdef")
        ids.append(run_id)
        record = {name: None for name in __import__("loopkeeper.local.runs", fromlist=["RUN_FIELDS"]).RUN_FIELDS}
        record.update(schema=1, run_id=run_id, changed_files=[], counts={})
        write_run_record(run_dir, record)
    assert [r["run_id"] for r in list_runs(state, "0123456789abcdef")] == ids
    assert re.fullmatch(r"\d{8}T\d{12}Z-[0-9a-f]{8}", new_run_id())


def test_state_subdirectories_are_private(isolated_env):
    state = _state(isolated_env)
    create_run_dir(state, "0123456789abcdef")
    for path in (state, state / "repos", state / "repos" / "0123456789abcdef"):
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o700, path


def test_registry_path_and_slug_stable_across_worktrees(repo, tmp_path, isolated_env):
    linked = tmp_path / "wt-elsewhere"
    git(repo, "worktree", "add", "-q", str(linked), "main")
    state = _state(isolated_env)
    register(state, resolve_repo(repo))
    first = dict(load_registry(state))
    register(state, resolve_repo(linked))
    assert load_registry(state) == first
    entry = next(iter(first.values()))
    assert entry["path"] == str(repo.resolve()) and entry["slug"] == "local/repo"


# --- 12. expected errors are redacted on stderr too ------------------------


def test_transport_error_on_stderr_is_redacted(repo, model_env, fake_model, isolated_env, capsys):
    from loopkeeper.errors import TransportError

    fake_model.error = TransportError(f"provider rejected Authorization: Bearer {SECRET_API_KEY}")
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 3
    err = capsys.readouterr().err
    assert "provider rejected" in err and "[redacted]" in err
    assert SECRET_API_KEY not in err
    assert SECRET_API_KEY not in json.dumps(_only_run(isolated_env, repo))


def test_error_before_key_resolution_is_redacted(repo, monkeypatch, capsys):
    monkeypatch.setenv("LOOPKEEPER_API_KEY", SECRET_API_KEY)
    monkeypatch.setenv("LOOPKEEPER_LOCAL_CONFIG", str(repo.parent / f"{SECRET_API_KEY}.json"))
    (repo.parent / f"{SECRET_API_KEY}.json").write_text("{bad json", encoding="utf-8")
    assert main(["local-review", "--repo", str(repo), "--committed", "--dry-run"]) == 2
    err = capsys.readouterr().err
    assert "local config is corrupt" in err and SECRET_API_KEY not in err


# --- 13. user-supplied revisions are never read as git options -------------


@pytest.mark.parametrize("value", ["-x", "--git-dir=/tmp", "--output=/tmp/out", "main two", "main\nx", ""])
def test_unsafe_base_revision_is_refused(repo, value):
    with pytest.raises(ConfigError, match="not a safe git revision"):
        resolve_base(repo, value or " ")


@pytest.mark.parametrize("value", ["--output=/tmp/out", "-p", "HEAD\x00", "feature x"])
def test_unsafe_head_revision_is_refused(repo, value):
    with pytest.raises(ConfigError, match="not a safe git revision"):
        workspace_mod.collect_diff(repo, resolve_base(repo, None), value, "committed", 80_000)


def test_unsafe_revision_flags_exit_with_config_error(repo, model_env, fake_model, capsys):
    assert main(["local-review", "--repo", str(repo), "--committed", "--base=--git-dir=/tmp"]) == 2
    assert main(["local-review", "--repo", str(repo), "--committed", "--head=--output=/tmp/x"]) == 2
    assert capsys.readouterr().err.count("not a safe git revision") == 2
    assert fake_model.calls == []


@pytest.mark.parametrize("value", ["main", "origin/main", "feature~1", "release/v1.2", "a" * 40])
def test_ordinary_revisions_still_validate(value):
    assert workspace_mod.check_revision(value, "--base") == value


# --- 14. git output is bounded at the subprocess ---------------------------


def _big_uncommitted_change(repo: Path, size: int) -> None:
    (repo / "big.txt").write_text("line of text\n" * (size // 13), encoding="utf-8")
    git(repo, "add", "big.txt")


def test_capped_git_read_stops_at_the_ceiling(repo):
    from loopkeeper.local.git import run_git_capped

    _big_uncommitted_change(repo, 3_000_000)
    data, truncated = run_git_capped(repo, ["diff", "--cached"], 10_000)
    assert truncated and len(data) == 10_000


def test_small_output_calls_refuse_oversized_output(repo):
    from loopkeeper.local.git import run_git_bytes

    _big_uncommitted_change(repo, 200_000)
    with pytest.raises(ConfigError, match="printed more than 1000 bytes"):
        run_git_bytes(repo, ["diff", "--cached"], max_bytes=1000)


def test_large_diff_is_truncated_evidence(repo, model_env, capsys):
    _big_uncommitted_change(repo, 3_000_000)
    assert main(["local-review", "--repo", str(repo), "--staged", "--max-diff-bytes", "5000", "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["diff_truncated"] is True and out["diff_bytes"] <= 5000


def test_file_lists_are_capped(repo, model_env, monkeypatch):
    monkeypatch.setattr(workspace_mod, "MAX_LISTED_FILES", 5)
    for i in range(12):
        (repo / f"untracked-{i}.txt").write_text("x\n", encoding="utf-8")
    collected = workspace_mod.collect_diff(repo, resolve_base(repo, None), "HEAD", "branch", 80_000)
    assert len(collected.untracked_files) == 5 and collected.file_lists_truncated is True
    assert collected.changed_files == ("app.py",)


def test_file_list_byte_cap_drops_partial_name(repo, monkeypatch):
    monkeypatch.setattr(workspace_mod, "MAX_FILE_LIST_BYTES", 40)
    for i in range(10):
        (repo / f"untracked-file-{i:02d}.txt").write_text("x\n", encoding="utf-8")
    names, cut = workspace_mod._capped_file_list(repo, ["ls-files", "--others", "--exclude-standard"])
    assert cut is True
    assert all(re.fullmatch(r"untracked-file-\d\d\.txt", name) for name in names)


def test_snapshot_sees_changes_past_any_cap(repo):
    _big_uncommitted_change(repo, 3_000_000)
    before = workspace_mod.worktree_snapshot(repo)
    with open(repo / "big.txt", "a", encoding="utf-8") as handle:
        handle.write("tail change\n")
    assert workspace_mod.worktree_snapshot(repo) != before
    (repo / "new untracked.txt").write_text("x\n", encoding="utf-8")
    assert workspace_mod.worktree_snapshot(repo) != before


# --- 15. evidence failures, context expansion and key reads are bounded ----


def test_failed_file_listing_is_an_error_not_empty(repo, monkeypatch):
    real = workspace_mod.run_git_capped

    def failing_ls_files(root, args, max_bytes, *, allow_failure=False):
        if "ls-files" in args:
            if allow_failure:
                return None, False
            raise ConfigError("git ls-files failed: simulated")
        return real(root, args, max_bytes, allow_failure=allow_failure)

    monkeypatch.setattr(workspace_mod, "run_git_capped", failing_ls_files)
    with pytest.raises(ConfigError, match="ls-files failed"):
        workspace_mod.collect_diff(repo, resolve_base(repo, None), "HEAD", "branch", 80_000)


def test_too_many_context_entries_are_refused(repo, model_env, capsys):
    names = "".join(f"docs/f{i}.md\n" for i in range(workspace_mod.MAX_CONTEXT_FILES + 1))
    _commit_on_main(repo, ".github/codex/context-files.txt", names.encode())
    assert main(["local-review", "--repo", str(repo), "--committed", "--dry-run"]) == 2
    assert f"more than {workspace_mod.MAX_CONTEXT_FILES} context files" in capsys.readouterr().err


def test_context_files_share_one_total_budget(repo, model_env, capsys):
    _commit_on_main(repo, "docs/a.md", b"a" * 70_000)
    _commit_on_main(repo, "docs/b.md", b"b" * 70_000)
    _commit_on_main(repo, ".github/codex/context-files.txt", b"docs/a.md\ndocs/b.md\n")
    assert main(["local-review", "--repo", str(repo), "--committed", "--dry-run"]) == 2
    err = capsys.readouterr().err
    assert "docs/b.md is larger than" in err and "bytes left" in err


def _write_key(path: Path, mode: int = 0o600, padding: int = 0) -> None:
    payload = {"schema": 1, "keys": {"k": base64.b64encode(b"k" * 32).decode()}, "pad": "x" * padding}
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(mode)


def test_trust_key_fifo_is_refused_without_blocking(tmp_path):
    fifo = tmp_path / "key-fifo"
    os.mkfifo(fifo)
    with pytest.raises(TrustError, match="regular file"):
        load_trust_key(fifo, create=False, repair_mode=False)


def test_oversized_trust_key_is_refused(tmp_path):
    path = tmp_path / "keys.json"
    _write_key(path, padding=workspace_mod.MAX_TRUST_KEY_BYTES)
    with pytest.raises(TrustError, match="larger than"):
        load_trust_key(path, create=False, repair_mode=False)


def test_loose_trust_key_needs_repair_mode(tmp_path):
    path = tmp_path / "keys.json"
    _write_key(path, mode=0o644)
    with pytest.raises(TrustError, match="chmod 600"):
        load_trust_key(path, create=False, repair_mode=False)
    assert load_trust_key(path, create=False, repair_mode=True) is not None
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
