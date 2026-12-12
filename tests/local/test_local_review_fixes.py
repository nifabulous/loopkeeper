"""Fixes to merged local-review behavior: prompt truncation, run order, the hook's cache, default bases."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import loopkeeper
from loopkeeper.cli import _FsTrustedReader, main
from loopkeeper.errors import TransportError
from loopkeeper.local import runs as runs_mod
from loopkeeper.local.hooks import base_candidates, expected_base, run_pre_push
from loopkeeper.local.registry import resolve_repo
from loopkeeper.local.runs import create_run_dir, list_runs
from loopkeeper.errors import ConfigError
from loopkeeper.local.workspace import collect_diff, resolve_base, stage_workspace
from loopkeeper.policy import load_policy
from loopkeeper.prompt import PreviousFinding, UntrustedArtifacts, render_review_prompt
from loopkeeper.redaction import RedactionResult, sanitize_with_metadata

from .conftest import CLEAN_REVIEW, P1_REVIEW, git

ZERO = "0" * 40
METADATA = '{"source": "loopkeeper local-review"}'


def _state(home: Path) -> Path:
    return home / ".local" / "state" / "loopkeeper"


def _runs(repo: Path, home: Path) -> list[dict]:
    return list_runs(_state(home), resolve_repo(repo).repo_id)


def _sha(repo: Path, rev: str = "HEAD") -> str:
    return git(repo, "rev-parse", rev).strip()


def _render_input(metadata: str, diff: str) -> str:
    resources = Path(loopkeeper.__file__).resolve().parent / "resources" / "local"
    policy = load_policy(resources / "review-policy.md", resources, _FsTrustedReader(resources))
    artifacts = UntrustedArtifacts(metadata=metadata, diff=diff, previous_review=None, checks=None)
    return render_review_prompt(policy, RedactionResult("safe", ()), artifacts).input_text


# --- 1. the prompt's own limit counts as truncation ---------------------------


def _coverage(metadata: str, diff: str, open_findings=None):
    resources = Path(loopkeeper.__file__).resolve().parent / "resources" / "local"
    policy = load_policy(resources / "review-policy.md", resources, _FsTrustedReader(resources))
    artifacts = UntrustedArtifacts(
        metadata=metadata, diff=diff, previous_review=None, checks=None, open_findings=open_findings
    )
    return render_review_prompt(policy, RedactionResult("safe", ()), artifacts)


def test_the_renderer_says_when_the_diff_is_cut_at_its_boundary():
    # Open findings (16,000 bytes at most) and the metadata (16,000 bytes kept ahead of the diff)
    # leave the diff the rest of the 120,000-byte input.
    findings = (PreviousFinding("f", "x" * 15_990),)
    metadata = "m" * 16_000
    low, high = 1, 100_000
    while low < high:  # the largest diff the renderer carries whole
        middle = (low + high + 1) // 2
        if _coverage(metadata, "x" * middle, findings).coverage.cut(trusted=False):
            high = middle - 1
        else:
            low = middle
    fits, over = "x" * low, "x" * (low + 1)
    assert sanitize_with_metadata(over, profile="code-review").text == over
    assert "[Truncated at" not in _coverage(metadata, fits, findings).input_text
    assert _coverage(metadata, over, findings).coverage.cut(trusted=False) == ("diff",)
    assert "[Truncated at" in _coverage(metadata, over, findings).input_text
    assert 85_000 < low < 90_000


def test_cut_sections_are_named_in_prompt_order():
    assert _coverage("m" * 110_000, "small diff").coverage.cut(trusted=False) == ("metadata",)
    assert _coverage(METADATA, "d" * 110_000).coverage.cut(trusted=False) == ("diff",)
    assert _coverage(METADATA, "small diff").coverage.cut(trusted=False) == ()


def test_a_metadata_only_cut_is_truncation_and_does_not_claim_a_cut_diff(
    repo, model_env, fake_model, isolated_env, capsys, tmp_path
):
    (repo / "big.txt").write_text("".join(f"line of text number {i}\n" for i in range(2000)), encoding="utf-8")
    git(repo, "add", "big.txt")  # about 46 KB of diff
    for i in range(1200):  # about 90 KB of names: more than the input has left after the diff
        (repo / f"untracked-file-with-a-long-name-to-fill-the-metadata-section-{i:04d}.txt").write_text("x\n")
    assert main(["local-review", "--repo", str(repo), "--dry-run"]) == 0
    dry_run = json.loads(capsys.readouterr().out)
    assert dry_run["diff_truncated"] is True
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo)]) == 0
    [run] = _runs(repo, isolated_env)
    assert run["diff_truncated"] is True
    staged = stage_workspace(
        root=repo,
        work_dir=tmp_path / "work",
        repo_slug="local/repo",
        base=resolve_base(repo, None),
        head_ref="HEAD",
        mode="branch",
        max_diff_bytes=80_000,
        max_output_bytes=50_000,
        key=None,
    )
    metadata = json.loads((staged.untrusted_root / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["diffTruncated"] is False  # only the metadata was cut


def test_review_cut_by_the_prompt_is_recorded_as_truncated(repo, model_env, fake_model, isolated_env):
    (repo / "big.txt").write_text("".join(f"line of text number {i}\n" for i in range(2000)), encoding="utf-8")
    git(repo, "add", "big.txt")
    for i in range(1200):
        (repo / f"untracked-file-with-a-long-name-to-fill-the-metadata-section-{i:04d}.txt").write_text("x\n")
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo)]) == 0
    [run] = _runs(repo, isolated_env)
    assert run["diff_truncated"] is True


# --- 2. run IDs only increase -------------------------------------------------


def test_run_ids_increase_even_when_the_clock_steps_back(isolated_env, monkeypatch):
    state = _state(isolated_env)
    first, _ = create_run_dir(state, "0123456789abcdef")
    real_new_run_id = runs_mod.new_run_id

    def clock_in_the_past(now=None):  # the wall clock reads 2000; an explicit moment is honored
        return real_new_run_id(now) if now is not None else "20000101T000000000000Z-00000000"

    monkeypatch.setattr(runs_mod, "new_run_id", clock_in_the_past)
    second, _ = create_run_dir(state, "0123456789abcdef")
    third, _ = create_run_dir(state, "0123456789abcdef")
    assert first < second < third
    assert [p.name for p in sorted((state / "repos" / "0123456789abcdef" / "runs").iterdir())] == [first, second, third]


def test_stray_entries_in_the_runs_folder_are_ignored(isolated_env):
    state = _state(isolated_env)
    first, _ = create_run_dir(state, "0123456789abcdef")
    runs = state / "repos" / "0123456789abcdef" / "runs"
    (runs / "zz-backup").mkdir()
    (runs / "notes.txt").write_text("mine\n", encoding="utf-8")
    second, _ = create_run_dir(state, "0123456789abcdef")
    assert first < second


def test_run_id_too_far_in_the_future_is_a_clear_error(isolated_env):
    state = _state(isolated_env)
    create_run_dir(state, "0123456789abcdef")
    (state / "repos" / "0123456789abcdef" / "runs" / "99991231T235959999999Z-00000000").mkdir()
    with pytest.raises(ConfigError, match="cannot create a run ID after"):
        create_run_dir(state, "0123456789abcdef")


# --- 3. the newest review of a commit decides the hook's cache ----------------


def _push(repo: Path) -> int:
    return run_pre_push(repo, f"refs/heads/feature {_sha(repo)} refs/heads/feature {ZERO}\n", os.environ, review=main)


def test_newer_failing_review_of_the_same_commit_is_not_overridden(repo, model_env, fake_model):
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 0
    fake_model.text = P1_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 0
    calls = len(fake_model.calls)
    assert _push(repo) == 1  # reviews again instead of passing on the older clean run
    assert len(fake_model.calls) == calls + 1


def test_newer_failing_review_under_another_base_spelling_still_counts(repo, model_env, fake_model):
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 0  # base refs/heads/main
    fake_model.text = P1_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) == 0  # same merge base
    calls = len(fake_model.calls)
    assert _push(repo) == 1
    assert len(fake_model.calls) == calls + 1


def test_newer_error_run_does_not_cancel_a_passing_review(repo, model_env, fake_model):
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 0
    fake_model.error = TransportError("connection refused")
    main(["local-review", "--repo", str(repo), "--committed"])
    fake_model.error = None
    calls = len(fake_model.calls)
    assert _push(repo) == 0
    assert len(fake_model.calls) == calls


# --- 4. hand reviews use the same full, remote-first bases as the hook ---------


def test_default_base_prefers_the_remote_tracking_branch(repo, tmp_path):
    assert resolve_base(repo, None).ref == "refs/heads/main"
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-q", "--no-verify", "origin", "main")
    git(repo, "fetch", "-q", "origin")
    git(repo, "tag", "origin/main", "feature")  # a tag shadowing the short name changes nothing
    assert resolve_base(repo, None).ref == "refs/remotes/origin/main"


def test_default_hand_base_matches_hook_base_in_a_fork(repo, tmp_path):
    first_feature = _sha(repo)
    (repo / "second.txt").write_text("second feature commit\n", encoding="utf-8")
    git(repo, "add", "second.txt")
    git(repo, "commit", "-qm", "second feature commit")

    origin = tmp_path / "origin.git"
    upstream = tmp_path / "upstream.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(tmp_path, "init", "-q", "--bare", str(upstream))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "remote", "add", "upstream", str(upstream))
    git(repo, "push", "-q", "--no-verify", "origin", "main")
    git(repo, "push", "-q", "--no-verify", "upstream", f"{first_feature}:refs/heads/main")
    git(repo, "fetch", "-q", "origin")
    git(repo, "fetch", "-q", "upstream")

    hand = resolve_base(repo, None)
    hook = expected_base(repo, _sha(repo), base_candidates(repo, None))
    assert hook is not None
    assert hand.ref == hook.ref == "refs/remotes/upstream/main"


def test_local_review_target_remote_uses_the_hook_target_base(repo, tmp_path, model_env, fake_model, isolated_env):
    first_feature = _sha(repo)
    (repo / "second.txt").write_text("second feature commit\n", encoding="utf-8")
    git(repo, "add", "second.txt")
    git(repo, "commit", "-qm", "second feature commit")

    origin = tmp_path / "origin-target.git"
    upstream = tmp_path / "upstream-target.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(tmp_path, "init", "-q", "--bare", str(upstream))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "remote", "add", "upstream", str(upstream))
    git(repo, "push", "-q", "--no-verify", "origin", "main")
    git(repo, "push", "-q", "--no-verify", "upstream", f"{first_feature}:refs/heads/main")
    git(repo, "fetch", "-q", "origin")
    git(repo, "fetch", "-q", "upstream")

    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed", "--remote", "upstream"]) == 0
    [run] = _runs(repo, isolated_env)
    hook = expected_base(repo, _sha(repo), base_candidates(repo, "upstream"))
    assert hook is not None
    assert run["base_ref"] == hook.ref == "refs/remotes/upstream/main"
    assert run["trusted_revision"] == hook.merge_base


def test_same_head_base_semantics_match_hand_and_hook(repo, tmp_path):
    remote = tmp_path / "same-head.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "branch", "-f", "main", "HEAD")
    git(repo, "push", "-q", "--no-verify", "origin", "HEAD:refs/heads/main")
    git(repo, "fetch", "-q", "origin")

    hook = expected_base(repo, _sha(repo), base_candidates(repo, None))
    assert hook is None
    with pytest.raises(ConfigError, match="could not resolve a base revision"):
        resolve_base(repo, None, allow_same_head=False)
    assert resolve_base(repo, None, allow_same_head=True).ref == "refs/remotes/origin/main"


def test_hand_review_with_the_default_base_satisfies_the_hook(repo, model_env, fake_model):
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 0
    calls = len(fake_model.calls)
    assert _push(repo) == 0
    assert len(fake_model.calls) == calls


# --- 5. the cache key: bases that share a merge base review the same input -----


def _diverge_bases(repo: Path) -> None:
    """`main` and `release` both move on after the merge base, with different commits."""
    git(repo, "checkout", "-q", "-b", "release", "main")
    (repo / "release.txt").write_text("release only\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "release work")
    git(repo, "checkout", "-q", "main")
    (repo / "main.txt").write_text("main only\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "main work")
    git(repo, "checkout", "-q", "feature")


def test_bases_sharing_a_merge_base_give_identical_review_input(repo):
    _diverge_bases(repo)
    on_main = collect_diff(repo, resolve_base(repo, "main"), "HEAD", "committed", 100_000)
    on_release = collect_diff(repo, resolve_base(repo, "release"), "HEAD", "committed", 100_000)
    assert _sha(repo, "main") != _sha(repo, "release")
    assert on_main.trusted_revision == on_release.trusted_revision  # same merge base
    assert on_main.diff == on_release.diff  # the bases' own commits are in neither
    assert on_main.changed_files == on_release.changed_files == ("app.py",)
    assert "main only" not in on_main.diff and "release only" not in on_release.diff


def test_review_against_one_base_covers_another_with_the_same_merge_base(repo, model_env, fake_model):
    _diverge_bases(repo)
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "release"]) == 0
    calls = len(fake_model.calls)
    assert _push(repo) == 0  # the hook's base is main; the reviewed input is the same
    assert len(fake_model.calls) == calls


# --- 6. a failure after the model replied is not passed over -----------------


def _fail_after_reply(monkeypatch) -> None:
    import loopkeeper.artifacts as artifacts

    def _broken(output_dir, files):
        raise OSError("disk full")

    monkeypatch.setattr(artifacts, "write_artifacts", _broken)


def test_failure_after_the_reply_is_recorded_apart_from_a_plain_error(
    repo, model_env, fake_model, isolated_env, monkeypatch
):
    fake_model.error = TransportError("connection refused")
    main(["local-review", "--repo", str(repo), "--committed"])
    fake_model.error = None
    fake_model.text = P1_REVIEW
    _fail_after_reply(monkeypatch)
    main(["local-review", "--repo", str(repo), "--committed"])
    statuses = [run["status"] for run in _runs(repo, isolated_env)]
    assert statuses == ["error", "error-after-reply"]


def test_failure_after_the_reply_does_not_let_an_older_clean_review_pass(repo, model_env, fake_model, monkeypatch):
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 0
    fake_model.text = P1_REVIEW  # the reply that is then lost
    with monkeypatch.context() as patch:
        _fail_after_reply(patch)
        main(["local-review", "--repo", str(repo), "--committed"])
    fake_model.text = CLEAN_REVIEW
    calls = len(fake_model.calls)
    assert _push(repo) == 0  # reviewed again rather than passing on the older clean run
    assert len(fake_model.calls) == calls + 1
