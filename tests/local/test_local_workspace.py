"""local.workspace: diff collection, trusted blobs, snapshot guard, signed staging."""

from __future__ import annotations

import os

import pytest

from loopkeeper.attestation import AttestationVerifier
from loopkeeper.errors import ConfigError, TrustError
from loopkeeper.local import workspace
from loopkeeper.local.workspace import (
    bound_utf8,
    collect_diff,
    load_trust_key,
    normalize_safe_rel_path,
    read_trusted_blob,
    resolve_base,
    stage_workspace,
)
from loopkeeper.manifest import load_manifest

from .conftest import git


@pytest.mark.parametrize("cap", [1, 5, 16, 40])
def test_bound_utf8_never_exceeds_tiny_caps(cap):
    text, truncated = bound_utf8("a" * 100, cap)
    assert truncated and len(text.encode("utf-8")) <= cap


def test_bound_utf8_keeps_short_text_and_character_boundaries():
    assert bound_utf8("hello", 10) == ("hello", False)
    text, truncated = bound_utf8("é" * 100, 60)
    assert truncated and len(text.encode("utf-8")) <= 60
    text.encode("utf-8").decode("utf-8")


@pytest.mark.parametrize(
    "raw", ["", "/etc/passwd", "../x", "a/../b", "a//b", "./a", "a\\b", "c:x", "a\x00b", "a/"]
)
def test_unsafe_trusted_paths_are_rejected(raw):
    with pytest.raises(TrustError):
        normalize_safe_rel_path(raw)


def test_resolve_base_prefers_main_and_honors_request(repo):
    assert resolve_base(repo, None).ref == "refs/heads/main"
    assert resolve_base(repo, "feature").ref == "feature"
    with pytest.raises(ConfigError, match="not found"):
        resolve_base(repo, "nope")


def test_committed_mode_sets_tree_sha_and_branch_mode_does_not(repo):
    base = resolve_base(repo, None)
    committed = collect_diff(repo, base, "HEAD", "committed", 80_000)
    assert committed.tree_sha and len(committed.tree_sha) == 40
    assert committed.changed_files == ("app.py",)
    assert committed.trusted_revision == git(repo, "rev-parse", "main").strip()
    assert collect_diff(repo, base, "HEAD", "branch", 80_000).tree_sha is None


def test_non_checked_out_head_requires_committed(repo):
    base = resolve_base(repo, None)
    with pytest.raises(ConfigError, match="requires --committed"):
        collect_diff(repo, base, "main", "branch", 80_000)


def test_no_merge_base_fails_closed(repo):
    git(repo, "checkout", "--orphan", "unrelated")
    (repo / "other.txt").write_text("x\n", encoding="utf-8")
    git(repo, "add", "other.txt")
    git(repo, "commit", "-m", "unrelated root")
    with pytest.raises(ConfigError, match="no merge base"):
        collect_diff(repo, resolve_base(repo, "main"), "HEAD", "committed", 80_000)


def test_symlink_policy_blob_is_rejected(repo):
    git(repo, "checkout", "main")
    policy = repo / ".github" / "codex" / "review-policy.md"
    policy.unlink()
    policy.symlink_to("../../docs/arch.md")
    git(repo, "commit", "-am", "symlink policy")
    with pytest.raises(TrustError, match="regular non-symlink"):
        read_trusted_blob(repo, "HEAD", ".github/codex/review-policy.md")


def test_traversal_in_context_list_is_rejected(repo, tmp_path):
    git(repo, "checkout", "main")
    (repo / ".github" / "codex" / "context-files.txt").write_text("../secrets.txt\n", encoding="utf-8")
    git(repo, "commit", "-am", "bad context")
    git(repo, "checkout", "feature")
    git(repo, "rebase", "main")
    with pytest.raises(TrustError, match="traversal"):
        stage_workspace(
            root=repo, work_dir=tmp_path / "ws", repo_slug="owner/name", base=resolve_base(repo, None),
            head_ref="HEAD", mode="committed", max_diff_bytes=80_000, max_output_bytes=50_000, key=None,
        )


def test_policy_missing_at_merge_base_explains_merge(repo, tmp_path):
    git(repo, "checkout", "main")
    git(repo, "rm", "-q", ".github/codex/review-policy.md")
    git(repo, "commit", "-m", "drop policy")
    git(repo, "checkout", "-b", "next")
    (repo / "app.py").write_text("print('v3')\n", encoding="utf-8")
    git(repo, "commit", "-am", "next change")
    with pytest.raises(ConfigError, match="merge it into the base branch"):
        stage_workspace(
            root=repo, work_dir=tmp_path / "ws", repo_slug="owner/name", base=resolve_base(repo, None),
            head_ref="HEAD", mode="committed", max_diff_bytes=80_000, max_output_bytes=50_000, key=None,
        )


def test_staged_workspace_passes_real_manifest_and_attestation_checks(repo, tmp_path):
    key = load_trust_key(tmp_path / "keys" / "k.json", create=True, repair_mode=True)
    staged = stage_workspace(
        root=repo, work_dir=tmp_path / "ws", repo_slug="owner/name", base=resolve_base(repo, None),
        head_ref="HEAD", mode="committed", max_diff_bytes=80_000, max_output_bytes=40_000, key=key,
    )
    manifest = load_manifest(staged.manifest_path, staged.trusted_root, staged.untrusted_root)
    AttestationVerifier().verify(manifest["trust"]["verification"]["record"], manifest, key.path)
    assert manifest["limits"]["max_output_bytes"] == 40_000
    assert staged.context_files == ("docs/arch.md",)
    assert (staged.trusted_root / "docs" / "arch.md").read_text(encoding="utf-8") == "architecture notes\n"


def test_trusted_files_come_from_merge_base_not_working_tree(repo, tmp_path):
    (repo / ".github" / "codex" / "review-policy.md").write_text("# tampered\n", encoding="utf-8")
    staged = stage_workspace(
        root=repo, work_dir=tmp_path / "ws", repo_slug="owner/name", base=resolve_base(repo, None),
        head_ref="HEAD", mode="branch", max_diff_bytes=80_000, max_output_bytes=50_000, key=None,
    )
    assert "tampered" not in (staged.trusted_root / "review-policy.md").read_text(encoding="utf-8")


def test_worktree_change_during_collection_retries_then_fails(repo, tmp_path, monkeypatch):
    counter = iter(range(100))
    monkeypatch.setattr(workspace, "worktree_snapshot", lambda root: str(next(counter)))
    with pytest.raises(ConfigError, match="work tree changed"):
        stage_workspace(
            root=repo, work_dir=tmp_path / "ws", repo_slug="owner/name", base=resolve_base(repo, None),
            head_ref="HEAD", mode="branch", max_diff_bytes=80_000, max_output_bytes=50_000, key=None,
        )


def test_committed_mode_ignores_worktree_changes(repo, tmp_path, monkeypatch):
    def changing(root):
        raise AssertionError("committed mode must not snapshot the work tree")

    monkeypatch.setattr(workspace, "worktree_snapshot", changing)
    staged = stage_workspace(
        root=repo, work_dir=tmp_path / "ws", repo_slug="owner/name", base=resolve_base(repo, None),
        head_ref="HEAD", mode="committed", max_diff_bytes=80_000, max_output_bytes=50_000, key=None,
    )
    assert staged.collected.changed_files == ("app.py",)


def test_trust_key_is_created_private_and_reused(tmp_path):
    path = tmp_path / "cfg" / "keys.json"
    assert load_trust_key(path, create=False, repair_mode=False) is None
    assert not path.exists()
    created = load_trust_key(path, create=True, repair_mode=True)
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    again = load_trust_key(path, create=False, repair_mode=False)
    assert again.secret == created.secret and again.key_id == "local-default"


def test_symlinked_trust_key_is_refused(tmp_path):
    real = tmp_path / "real.json"
    load_trust_key(real, create=True, repair_mode=True)
    link = tmp_path / "link.json"
    link.symlink_to(real)
    with pytest.raises(TrustError, match="symlink"):
        load_trust_key(link, create=False, repair_mode=False)
