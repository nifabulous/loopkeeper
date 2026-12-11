"""`loopkeeper hooks pre-push`: the push gate (spec 7.3 to 7.9b), run in-process with the fake model."""

from __future__ import annotations

import io
import os
import sys
from pathlib import Path

import pytest

from loopkeeper.cli import main
from loopkeeper.errors import ConfigError, TransportError
from loopkeeper.local import git as git_mod
from loopkeeper.local.hooks import (
    MAX_PUSH_INPUT_BYTES,
    ExpectedBase,
    base_candidates,
    exempt_remote,
    parse_push_lines,
    passing_record,
    read_push_input,
    run_pre_push,
)
from loopkeeper.local.registry import resolve_repo
from loopkeeper.local.runs import list_runs

from .conftest import CLEAN_REVIEW, P1_REVIEW, P2_REVIEW, git

ZERO = "0" * 40
P3_REVIEW = (
    "Minor note.\n\n"
    '<!-- loopkeeper-verdict: {"schema":2,"verdict":"COMMENT","findings":['
    '{"sev":"P3","state":"NEW","file":"app.py","cat":"maintainability","id":"v2-style"}]} -->'
)


def _state(home: Path) -> Path:
    return home / ".local" / "state" / "loopkeeper"


def _sha(repo: Path, rev: str = "HEAD") -> str:
    return git(repo, "rev-parse", rev).strip()


def _line(local_ref: str, local_sha: str, remote_ref: str | None = None, remote_sha: str = ZERO) -> str:
    return f"{local_ref} {local_sha} {remote_ref or local_ref} {remote_sha}\n"


def _push(repo: Path, stdin: str, **env: str) -> int:
    return run_pre_push(repo, stdin, {**os.environ, **env}, review=main)


def _runs(repo: Path, home: Path) -> list[dict]:
    return list_runs(_state(home), resolve_repo(repo).repo_id)


def _add_origin(repo: Path, tmp_path: Path, *, push_main: bool = True) -> Path:
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    if push_main:
        git(repo, "push", "-q", "--no-verify", "origin", "main")
    return remote


def _sent_to_model(fake_model) -> str:
    return "\n".join(call.request.input_text for call in fake_model.calls)


def _stdin(text: str | bytes) -> io.TextIOWrapper:
    data = text.encode("utf-8") if isinstance(text, str) else text
    return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")


# --- parsing ------------------------------------------------------------------


def test_parse_push_lines_accepts_sha1_and_sha256():
    sha256 = "a" * 64
    refs = parse_push_lines(f"refs/heads/x {'b' * 40} refs/heads/x {ZERO}\n\nrefs/heads/y {sha256} refs/heads/y {sha256}\n")
    assert [(r.local_ref, r.is_deletion) for r in refs] == [("refs/heads/x", False), ("refs/heads/y", False)]
    assert parse_push_lines(f"(delete) {ZERO} refs/heads/x {'c' * 40}")[0].is_deletion


@pytest.mark.parametrize("line", ["refs/heads/x abc refs/heads/x 000", f"refs/heads/x {ZERO} refs/heads/x", f"a --upload-pack=x b {ZERO}"])
def test_parse_push_lines_rejects_malformed_input(line):
    with pytest.raises(ConfigError, match="malformed pre-push input"):
        parse_push_lines(line)


def test_push_input_at_the_cap_is_read_and_over_it_is_refused():
    exact = b"x" * MAX_PUSH_INPUT_BYTES
    assert read_push_input(io.BytesIO(exact)) == exact.decode()
    with pytest.raises(ConfigError, match="larger than"):
        read_push_input(io.BytesIO(exact + b"\n"))


class _ShortReads(io.RawIOBase):
    """A stream whose read() returns at most *chunk* bytes, as a pipe may."""

    def __init__(self, data: bytes, chunk: int):
        self._data, self._chunk = data, chunk

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        take = self._chunk if size < 0 else min(size, self._chunk)
        part, self._data = self._data[:take], self._data[take:]
        return part


def test_short_reads_are_collected_until_the_end():
    lines = "".join(_line(f"refs/heads/b{i}", f"{i:040x}") for i in range(50))
    assert read_push_input(_ShortReads(lines.encode(), 7)) == lines


def test_short_reads_over_the_cap_are_refused():
    with pytest.raises(ConfigError, match="larger than"):
        read_push_input(_ShortReads(b"x" * (MAX_PUSH_INPUT_BYTES + 10), 65_536))


def test_push_input_cap_counts_bytes_not_characters():
    with pytest.raises(ConfigError, match="larger than"):
        read_push_input(io.BytesIO("é".encode() * (MAX_PUSH_INPUT_BYTES // 2 + 1)))


def test_non_utf8_ref_names_are_read_not_crashed_on():
    line = f"refs/heads/caf\xe9 {'a' * 40} refs/heads/caf\xe9 {ZERO}\n".encode("latin-1")
    [push] = parse_push_lines(read_push_input(io.BytesIO(line)))
    assert push.local_sha == "a" * 40


def test_source_expression_with_spaces_is_parsed():
    [push] = parse_push_lines(f"HEAD^{{/fix bug}} {'a' * 40} refs/heads/x {ZERO}\n")
    assert (push.local_ref, push.remote_ref) == ("HEAD^{/fix bug}", "refs/heads/x")


def test_oversized_push_input_blocks_through_the_cli(repo, monkeypatch, capsys):
    deletions = f"(delete) {ZERO} refs/heads/x {'a' * 40}\n" * (MAX_PUSH_INPUT_BYTES // 100)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "stdin", _stdin(deletions + _line("refs/heads/main", _sha(repo, "main"))))
    assert main(["hooks", "pre-push"]) == 1
    assert "larger than" in capsys.readouterr().err


# --- base selection (7.6) -----------------------------------------------------


def test_base_candidates_never_borrow_another_remotes_state(repo, tmp_path):
    assert base_candidates(repo, None) == ("refs/heads/main", "refs/heads/master")
    _add_origin(repo, tmp_path, push_main=False)
    git(repo, "remote", "add", "upstream", str(tmp_path / "remote.git"))
    git(repo, "remote", "add", "team/up", str(tmp_path / "remote.git"))
    local = ("refs/heads/main", "refs/heads/master")
    assert base_candidates(repo, "team/up") == (
        "refs/remotes/team/up/main",
        "refs/remotes/team/up/master",
        "refs/remotes/upstream/main",
        "refs/remotes/upstream/master",
        *local,
    )
    assert base_candidates(repo, "upstream") == ("refs/remotes/upstream/main", "refs/remotes/upstream/master", *local)
    assert base_candidates(repo, None)[:4] == (
        "refs/remotes/origin/main",
        "refs/remotes/origin/master",
        "refs/remotes/upstream/main",
        "refs/remotes/upstream/master",
    )
    assert base_candidates(repo, "https://example.invalid/x.git") == ()
    assert base_candidates(repo, "-bad") == ()


def test_only_a_configured_pushed_remote_can_exempt(repo, tmp_path):
    _add_origin(repo, tmp_path, push_main=False)
    git(repo, "remote", "add", "team/up", str(tmp_path / "remote.git"))
    assert exempt_remote(repo, "team/up") == "team/up"
    assert exempt_remote(repo, None) == "origin"
    assert exempt_remote(repo, "../elsewhere.git") is None
    assert exempt_remote(repo, "https://example.invalid/x.git") is None


def test_git_never_reads_replace_objects_or_grafts():
    env = git_mod._git_env()
    assert env["GIT_NO_REPLACE_OBJECTS"] == "1" and env["GIT_GRAFT_FILE"] == os.path.join(os.devnull, "none")
    assert "GIT_REPLACE_REF_BASE" not in env


def test_grafts_are_ignored_and_git_errors_stay_readable(repo):
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "grafts").write_text(_sha(repo) + "\n", encoding="utf-8")
    assert git_mod.run_git(repo, ["rev-list", "--count", "HEAD"]).strip() == "2"
    with pytest.raises(ConfigError, match="fatal: Not a valid object name"):
        git_mod.run_git(repo, ["merge-base", "main", "no-such-ref"])


# --- the cache check (7.7) ----------------------------------------------------


FINGERPRINT = "sha256:" + "a" * 64


def _record(**overrides):
    record = {
        "schema": 2,
        "config": {"fingerprint": FINGERPRINT},
        "head_sha": "h",
        "tree_sha": "t",
        "base_ref": "main",
        "trusted_revision": "m",
        "mode": "committed",
        "valid": True,
        "verdict": "COMMENT",
        "diff_truncated": False,
        "counts": {"p1": 0, "p2": 0, "p3": 1},
    }
    record.update(overrides)
    return record


BASE = ExpectedBase(ref="main", merge_base="m")


def test_passing_record_matches_exact_head_only():
    assert passing_record([_record()], head_sha="h", tree_sha="t", base=BASE, allow_p2=False, config_fingerprint=FINGERPRINT)


@pytest.mark.parametrize(
    "override",
    [
        {"head_sha": "other"},
        {"tree_sha": "other"},
        {"trusted_revision": "other"},
        {"mode": "branch"},
        {"valid": False},
        {"valid": "true"},
        {"verdict": "UNKNOWN"},
        {"diff_truncated": True},
        {"diff_truncated": None},
        {"counts": {"p1": 1, "p2": 0}},
        {"counts": {"p1": 0, "p2": 1}},
        {"counts": None},
    ],
)
def test_passing_record_rejects_each_mismatch(override):
    assert passing_record([_record(**override)], head_sha="h", tree_sha="t", base=BASE, allow_p2=False, config_fingerprint=FINGERPRINT) is None


def test_passing_record_allows_p2_only_when_asked():
    record = _record(counts={"p1": 0, "p2": 2})
    assert passing_record([record], head_sha="h", tree_sha="t", base=BASE, allow_p2=False, config_fingerprint=FINGERPRINT) is None
    assert passing_record([record], head_sha="h", tree_sha="t", base=BASE, allow_p2=True, config_fingerprint=FINGERPRINT) is record


# --- gate decisions -----------------------------------------------------------


def test_skip_env_allows_everything(repo, fake_model):
    assert _push(repo, _line("refs/heads/main", _sha(repo)), SKIP_LOOPKEEPER_PRE_PUSH="1") == 0
    assert fake_model.calls == []


def test_bare_repository_is_skipped(repo, tmp_path):
    bare = tmp_path / "bare.git"
    git(tmp_path, "clone", "-q", "--bare", str(repo), str(bare))
    assert run_pre_push(bare, _line("refs/heads/main", _sha(repo)), os.environ) == 0


@pytest.mark.parametrize(
    "line",
    [
        _line("refs/heads/main", "a" * 40),
        _line("refs/heads/feature", "a" * 40, "refs/heads/main"),
        f"(delete) {ZERO} refs/heads/main {'a' * 40}\n",
    ],
    ids=["local-main", "remote-main", "delete-main"],
)
def test_direct_pushes_to_main_are_blocked(repo, fake_model, capsys, line):
    assert _push(repo, line) == 1
    assert "direct pushes to main are blocked" in capsys.readouterr().err
    assert fake_model.calls == []


def test_unset_up_repo_may_push_main(tmp_path, fake_model, capsys):
    other = tmp_path / "unrelated"
    other.mkdir()
    git(other, "init", "-q", "--initial-branch=main")
    git(other, "commit", "-q", "--allow-empty", "-m", "init")
    assert run_pre_push(other, _line("refs/heads/main", _sha(other)), os.environ, review=main) == 0
    assert "not set up for Loopkeeper" in capsys.readouterr().out


def test_main_block_applies_even_after_a_good_ref(repo, model_env, fake_model, capsys):
    stdin = _line("refs/heads/feature", _sha(repo)) + _line("refs/heads/main", _sha(repo, "main"))
    assert _push(repo, stdin) == 1
    assert fake_model.calls == []


def test_allow_main_push_reviews_main_against_its_remote(repo, tmp_path, model_env, fake_model, isolated_env):
    _add_origin(repo, tmp_path)
    git(repo, "checkout", "-q", "main")
    (repo / "app.py").write_text("print('main edit')\n", encoding="utf-8")
    git(repo, "commit", "-qam", "edit on main")
    fake_model.text = CLEAN_REVIEW
    assert _push(repo, _line("refs/heads/main", _sha(repo))) == 1
    assert _push(repo, _line("refs/heads/main", _sha(repo)), ALLOW_MAIN_PUSH="1") == 0
    assert _runs(repo, isolated_env)[0]["base_ref"] == "refs/remotes/origin/main"


def test_branch_deletion_is_skipped(repo, fake_model):
    assert _push(repo, f"(delete) {ZERO} refs/heads/feature {'a' * 40}\n") == 0
    assert fake_model.calls == []


def test_repo_without_policy_on_its_base_is_not_gated(tmp_path, fake_model, capsys):
    other = tmp_path / "unrelated"
    other.mkdir()
    git(other, "init", "-q", "--initial-branch=main")
    (other / "x.txt").write_text("x\n", encoding="utf-8")
    git(other, "add", "-A")
    git(other, "commit", "-qm", "init")
    git(other, "checkout", "-qb", "feature")
    (other / "x.txt").write_text("y\n", encoding="utf-8")
    git(other, "commit", "-qam", "change")
    assert run_pre_push(other, _line("refs/heads/feature", _sha(other)), os.environ, review=main) == 0
    assert "not set up for Loopkeeper" in capsys.readouterr().out
    assert fake_model.calls == []


def test_clean_review_passes_and_is_recorded_as_hook(repo, model_env, fake_model, isolated_env):
    fake_model.text = P3_REVIEW
    assert _push(repo, _line("refs/heads/feature", _sha(repo))) == 0
    [run] = _runs(repo, isolated_env)
    assert (run["trigger"], run["mode"], run["head_sha"]) == ("hook", "committed", _sha(repo))
    assert run["base_ref"] == "refs/heads/main" and run["diff_truncated"] is False
    assert run["trusted_revision"] == _sha(repo, "main")


def test_second_push_uses_the_cached_record(repo, model_env, fake_model, capsys):
    fake_model.text = CLEAN_REVIEW
    line = _line("refs/heads/feature", _sha(repo))
    assert _push(repo, line) == 0
    assert _push(repo, line) == 0
    assert len(fake_model.calls) == 1
    assert "already passed" in capsys.readouterr().out


def test_cli_run_with_same_base_is_reused(repo, model_env, fake_model):
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "refs/heads/main"]) == 0
    assert _push(repo, _line("refs/heads/feature", _sha(repo))) == 0
    assert len(fake_model.calls) == 1


def test_cli_run_with_short_base_name_is_reused(repo, model_env, fake_model):
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) == 0
    assert _push(repo, _line("refs/heads/feature", _sha(repo))) == 0
    assert len(fake_model.calls) == 1  # same merge base as refs/heads/main


def test_base_spelling_does_not_split_the_cache_key():
    record = _record(base_ref="origin/main")
    assert passing_record([record], head_sha="h", tree_sha="t", base=BASE, allow_p2=False, config_fingerprint=FINGERPRINT) is record


def test_branch_mode_run_is_not_reused(repo, model_env, fake_model):
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo)]) == 0
    assert _push(repo, _line("refs/heads/feature", _sha(repo))) == 0
    assert len(fake_model.calls) == 2


def test_p2_blocks_unless_allowed(repo, model_env, fake_model, capsys, isolated_env):
    fake_model.text = P2_REVIEW
    line = _line("refs/heads/feature", _sha(repo))
    assert _push(repo, line) == 1
    assert "did not record a passing result" in capsys.readouterr().err
    assert _runs(repo, isolated_env)[0]["exit_code"] == 5  # the hook ran local-review with --fail-on-p2
    assert _push(repo, line, ALLOW_P2_PUSH="1") == 0
    assert len(fake_model.calls) == 1  # the P2 run is reused once P2 is allowed


def test_allow_p2_runs_the_review_with_the_p1_gate(repo, model_env, fake_model, isolated_env):
    fake_model.text = P2_REVIEW
    assert _push(repo, _line("refs/heads/feature", _sha(repo)), ALLOW_P2_PUSH="1") == 0
    assert _runs(repo, isolated_env)[0]["exit_code"] == 0  # --fail-on-p1 lets a P2-only review exit 0


def test_p1_blocks_even_with_p2_allowed(repo, model_env, fake_model):
    fake_model.text = P1_REVIEW
    assert _push(repo, _line("refs/heads/feature", _sha(repo)), ALLOW_P2_PUSH="1") == 1


def test_malformed_trailer_blocks(repo, model_env, fake_model):
    fake_model.text = CLEAN_REVIEW + "\ntrailing text"
    assert _push(repo, _line("refs/heads/feature", _sha(repo))) == 1


def test_transport_failure_blocks(repo, model_env, fake_model, isolated_env):
    fake_model.error = TransportError("connection refused")
    assert _push(repo, _line("refs/heads/feature", _sha(repo))) == 1
    assert _runs(repo, isolated_env)[0]["status"] == "error"


def test_missing_credentials_block(repo, fake_model, monkeypatch):
    monkeypatch.delenv("LOOPKEEPER_API_KEY", raising=False)
    assert _push(repo, _line("refs/heads/feature", _sha(repo))) == 1
    assert fake_model.calls == []


def test_failure_reason_never_blames_an_older_run(repo, model_env, fake_model, monkeypatch, capsys):
    fake_model.text = CLEAN_REVIEW
    argv = ["local-review", "--repo", str(repo), "--committed", "--base", "refs/heads/main", "--max-diff-bytes", "1"]
    assert main(argv) == 0  # an old truncated run for the same target
    monkeypatch.delenv("LOOPKEEPER_API_KEY", raising=False)
    capsys.readouterr()
    assert _push(repo, _line("refs/heads/feature", _sha(repo))) == 1
    err = capsys.readouterr().err
    assert "split the change" not in err and "recorded no run" in err


def test_unexpected_errors_still_block_with_a_message(repo, monkeypatch, capsys):
    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("loopkeeper.local.hooks.run_pre_push", explode)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "stdin", _stdin(""))
    assert main(["hooks", "pre-push"]) == 1
    assert "unexpected RuntimeError: boom" in capsys.readouterr().err


def test_every_ref_is_checked(repo, model_env, fake_model):
    fake_model.text = CLEAN_REVIEW
    first = _sha(repo)
    git(repo, "checkout", "-qb", "second", "main")
    (repo / "docs" / "arch.md").write_text("changed notes\n", encoding="utf-8")
    git(repo, "commit", "-qam", "docs change")
    second = _sha(repo)
    stdin = _line("refs/heads/feature", first) + _line("refs/heads/second", second)
    assert _push(repo, stdin) == 0
    assert len(fake_model.calls) == 2
    fake_model.text = P1_REVIEW
    git(repo, "commit", "-q", "--allow-empty", "-m", "empty")
    stdin = _line("refs/heads/feature", first) + _line("refs/heads/second", _sha(repo))
    assert _push(repo, stdin) == 1


def test_first_failing_ref_stops_the_push(repo, model_env, fake_model):
    fake_model.text = P1_REVIEW
    first = _sha(repo)
    git(repo, "checkout", "-qb", "second", "main")
    (repo / "docs" / "arch.md").write_text("changed notes\n", encoding="utf-8")
    git(repo, "commit", "-qam", "docs change")
    stdin = _line("refs/heads/feature", first) + _line("refs/heads/second", _sha(repo))
    assert _push(repo, stdin) == 1
    assert len(fake_model.calls) == 1


def test_annotated_tag_is_peeled_to_its_commit(repo, model_env, fake_model, isolated_env):
    fake_model.text = CLEAN_REVIEW
    git(repo, "tag", "-a", "v1", "-m", "release")
    tag_object = _sha(repo, "v1")
    assert tag_object != _sha(repo)
    assert _push(repo, _line("refs/tags/v1", tag_object)) == 0
    assert _runs(repo, isolated_env)[0]["head_sha"] == _sha(repo)


def test_no_base_blocks_without_a_model_call(repo, model_env, fake_model, capsys):
    git(repo, "checkout", "-qb", "at-main", "main")
    assert _push(repo, _line("refs/heads/at-main", _sha(repo))) == 1
    assert "no base to review" in capsys.readouterr().err
    assert fake_model.calls == []


def test_commit_already_on_remote_base_passes(repo, tmp_path, model_env, fake_model, capsys):
    _add_origin(repo, tmp_path)
    git(repo, "checkout", "-qb", "at-main", "main")
    assert _push(repo, _line("refs/heads/at-main", _sha(repo))) == 0
    assert "already on refs/remotes/origin/main" in capsys.readouterr().out
    assert fake_model.calls == []


def test_commit_on_origin_main_is_exempt_even_when_local_main_is_stale(repo, tmp_path, model_env, fake_model, capsys):
    _add_origin(repo, tmp_path)
    git(repo, "checkout", "-q", "main")
    (repo / "docs" / "arch.md").write_text("merged by someone else\n", encoding="utf-8")
    git(repo, "commit", "-qam", "upstream work")
    git(repo, "push", "-q", "--no-verify", "origin", "main")
    git(repo, "fetch", "-q", "origin")
    git(repo, "reset", "-q", "--hard", "HEAD~1")  # local main is now behind origin/main
    git(repo, "checkout", "-qb", "fresh", "refs/remotes/origin/main")
    assert _push(repo, _line("refs/heads/fresh", _sha(repo))) == 0
    assert "already on refs/remotes/origin/main" in capsys.readouterr().out
    assert fake_model.calls == []


def test_commit_on_any_branch_of_the_pushed_remote_is_exempt(repo, tmp_path, model_env, fake_model, capsys):
    _add_origin(repo, tmp_path)
    git(repo, "push", "-q", "--no-verify", "origin", "feature:release-1")
    git(repo, "fetch", "-q", "origin")
    git(repo, "tag", "-a", "v1.0", "-m", "release", "refs/remotes/origin/release-1")
    assert _push(repo, _line("refs/tags/v1.0", _sha(repo, "v1.0"))) == 0
    assert "already on refs/remotes/origin/release-1" in capsys.readouterr().out
    assert fake_model.calls == []


def test_unrelated_history_is_not_exempt(repo, tmp_path, model_env, fake_model, capsys):
    _add_origin(repo, tmp_path)
    git(repo, "checkout", "-q", "--orphan", "orphan")
    git(repo, "commit", "-qm", "unrelated root")
    assert _push(repo, _line("refs/heads/orphan", _sha(repo))) == 1
    assert "no base to review" in capsys.readouterr().err
    assert fake_model.calls == []


@pytest.mark.parametrize("commit_kind", ["based-on-origin-main", "no-net-change", "already-on-origin"])
def test_url_push_is_blocked_whatever_origin_holds(repo, tmp_path, model_env, fake_model, capsys, commit_kind):
    _add_origin(repo, tmp_path)
    if commit_kind == "already-on-origin":
        git(repo, "checkout", "-qb", "at-main", "refs/remotes/origin/main")
    else:
        git(repo, "checkout", "-qb", "topic", "refs/remotes/origin/main")
        git(repo, "commit", "-q", "--allow-empty", "-m", "empty")
        if commit_kind == "based-on-origin-main":
            (repo / "mine.py").write_text("print('mine')\n", encoding="utf-8")
            git(repo, "add", "mine.py")
            git(repo, "commit", "-qm", "mine")
    fake_model.text = CLEAN_REVIEW
    stdin = _line("refs/heads/x", _sha(repo))
    assert run_pre_push(repo, stdin, os.environ, remote=str(tmp_path / "other.git"), review=main) == 1
    assert "not a configured remote" in capsys.readouterr().err
    assert fake_model.calls == []


def test_push_to_upstream_never_uses_the_forks_main_as_base(repo, tmp_path, model_env, fake_model, isolated_env):
    _add_origin(repo, tmp_path)  # origin is the fork
    upstream = tmp_path / "upstream.git"
    git(tmp_path, "init", "-q", "--bare", str(upstream))
    git(repo, "remote", "add", "upstream", str(upstream))
    git(repo, "push", "-q", "--no-verify", "upstream", "main")
    git(repo, "checkout", "-q", "main")
    (repo / "fork_only.py").write_text("print('unreviewed on the fork main')\n", encoding="utf-8")
    git(repo, "add", "fork_only.py")
    git(repo, "commit", "-qm", "fork main commit")
    git(repo, "push", "-q", "--no-verify", "origin", "main")
    git(repo, "fetch", "-q", "--all")
    git(repo, "checkout", "-qb", "topic", "refs/remotes/origin/main")
    git(repo, "commit", "-q", "--allow-empty", "-m", "topic")
    fake_model.text = CLEAN_REVIEW
    assert run_pre_push(repo, _line("refs/heads/topic", _sha(repo)), os.environ, remote="upstream", review=main) == 0
    assert "unreviewed on the fork main" in _sent_to_model(fake_model)
    assert _runs(repo, isolated_env)[0]["base_ref"] == "refs/remotes/upstream/main"


def test_fork_branch_is_reviewed_against_the_closest_base(repo, tmp_path, model_env, fake_model, isolated_env):
    _add_origin(repo, tmp_path)  # origin is the fork; its main stays behind
    upstream = tmp_path / "upstream.git"
    git(tmp_path, "init", "-q", "--bare", str(upstream))
    git(repo, "remote", "add", "upstream", str(upstream))
    git(repo, "checkout", "-q", "main")
    (repo / "upstream_only.py").write_text("print('already merged upstream')\n", encoding="utf-8")
    git(repo, "add", "upstream_only.py")
    git(repo, "commit", "-qm", "upstream work")
    git(repo, "push", "-q", "--no-verify", "upstream", "main")
    git(repo, "fetch", "-q", "upstream")
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    git(repo, "checkout", "-qb", "topic", "refs/remotes/upstream/main")
    (repo / "mine.py").write_text("print('my change')\n", encoding="utf-8")
    git(repo, "add", "mine.py")
    git(repo, "commit", "-qm", "mine")
    fake_model.text = CLEAN_REVIEW
    assert run_pre_push(repo, _line("refs/heads/topic", _sha(repo)), os.environ, remote="origin", review=main) == 0
    sent = _sent_to_model(fake_model)
    assert "my change" in sent and "already merged upstream" not in sent
    assert _runs(repo, isolated_env)[0]["base_ref"] == "refs/remotes/upstream/main"


def test_stale_origin_master_loses_to_current_origin_main(repo, tmp_path, model_env, fake_model, isolated_env):
    remote = _add_origin(repo, tmp_path)
    git(repo, "push", "-q", "--no-verify", "origin", "main~0:refs/heads/master")
    git(repo, "checkout", "-q", "main")
    (repo / "docs" / "arch.md").write_text("newer main\n", encoding="utf-8")
    git(repo, "commit", "-qam", "newer main")
    git(repo, "push", "-q", "--no-verify", "origin", "main")
    git(repo, "fetch", "-q", "origin")
    git(repo, "checkout", "-qb", "topic")
    (repo / "mine.py").write_text("print('mine')\n", encoding="utf-8")
    git(repo, "add", "mine.py")
    git(repo, "commit", "-qm", "mine")
    fake_model.text = CLEAN_REVIEW
    assert _push(repo, _line("refs/heads/topic", _sha(repo))) == 0
    assert _runs(repo, isolated_env)[0]["base_ref"] == "refs/remotes/origin/main"
    assert remote.exists()


@pytest.mark.parametrize("make_change", ["empty", "revert"])
def test_commit_with_no_net_change_passes_without_review(repo, model_env, fake_model, capsys, make_change):
    git(repo, "checkout", "-qb", "noop", "main")
    if make_change == "empty":
        git(repo, "commit", "-q", "--allow-empty", "-m", "trigger CI")
    else:
        (repo / "app.py").write_text("print('temporary')\n", encoding="utf-8")
        git(repo, "commit", "-qam", "temporary")
        git(repo, "revert", "--no-edit", "HEAD")
    assert _push(repo, _line("refs/heads/noop", _sha(repo))) == 0
    assert "no changes against refs/heads/main" in capsys.readouterr().out
    assert fake_model.calls == []


def test_commit_on_another_remote_is_not_already_on_the_pushed_one(repo, tmp_path, model_env, fake_model, capsys):
    _add_origin(repo, tmp_path)
    upstream = tmp_path / "upstream.git"
    git(tmp_path, "init", "-q", "--bare", str(upstream))
    git(repo, "remote", "add", "upstream", str(upstream))
    git(repo, "checkout", "-qb", "at-main", "main")
    stdin = _line("refs/heads/at-main", _sha(repo))
    assert run_pre_push(repo, stdin, os.environ, remote="upstream", review=main) == 1
    assert "no base to review" in capsys.readouterr().err
    assert run_pre_push(repo, stdin, os.environ, remote="origin", review=main) == 0
    assert fake_model.calls == []


@pytest.mark.parametrize("shadow", [("tag", "origin/main"), ("branch", "origin/main")])
def test_local_ref_named_like_the_remote_does_not_exempt(repo, model_env, fake_model, capsys, shadow):
    git(repo, "checkout", "-qb", "at-main", "main")
    git(repo, *shadow)
    assert _push(repo, _line("refs/heads/at-main", _sha(repo))) == 1
    assert "no base to review" in capsys.readouterr().err
    assert fake_model.calls == []


def test_commits_on_local_main_are_reviewed_against_the_remote(repo, tmp_path, model_env, fake_model, isolated_env):
    _add_origin(repo, tmp_path)
    git(repo, "checkout", "-q", "main")
    (repo / "local_only.py").write_text("print('committed on local main by mistake')\n", encoding="utf-8")
    git(repo, "add", "local_only.py")
    git(repo, "commit", "-qm", "local main commit")
    git(repo, "checkout", "-qb", "topic")
    git(repo, "commit", "-q", "--allow-empty", "-m", "topic")
    fake_model.text = CLEAN_REVIEW
    assert _push(repo, _line("refs/heads/topic", _sha(repo))) == 0
    assert "committed on local main by mistake" in _sent_to_model(fake_model)
    assert _runs(repo, isolated_env)[0]["base_ref"] == "refs/remotes/origin/main"


def test_policy_in_pushed_commit_keeps_the_gate_on_without_base_branches(repo, model_env, fake_model, capsys):
    git(repo, "branch", "-m", "main", "trunk")
    assert _push(repo, _line("refs/heads/feature", _sha(repo))) == 1
    assert "no base to review" in capsys.readouterr().err
    assert fake_model.calls == []


def test_truncated_review_never_passes(repo, model_env, fake_model, isolated_env, capsys):
    (repo / "generated.txt").write_text("generated line of text\n" * 6000, encoding="utf-8")
    git(repo, "add", "generated.txt")
    git(repo, "commit", "-qm", "large change")
    fake_model.text = CLEAN_REVIEW
    assert _push(repo, _line("refs/heads/feature", _sha(repo))) == 1
    err = capsys.readouterr().err
    assert "larger than the review can read at once" in err and "split the change" in err
    assert _runs(repo, isolated_env)[0]["diff_truncated"] is True


def test_truncated_cli_run_is_not_reused(repo, model_env, fake_model):
    fake_model.text = CLEAN_REVIEW
    argv = ["local-review", "--repo", str(repo), "--committed", "--base", "refs/heads/main", "--max-diff-bytes", "1"]
    assert main(argv) == 0
    assert _push(repo, _line("refs/heads/feature", _sha(repo))) == 0
    assert len(fake_model.calls) == 2


def test_replaced_commit_is_reviewed_as_pushed(repo, model_env, fake_model):
    benign = _sha(repo)
    git(repo, "checkout", "-qb", "evil", "main")
    (repo / "app.py").write_text("print('the real pushed content')\n", encoding="utf-8")
    git(repo, "commit", "-qam", "real")
    real = _sha(repo)
    git(repo, "replace", real, benign)
    fake_model.text = CLEAN_REVIEW
    assert _push(repo, _line("refs/heads/evil", real)) == 0
    assert "the real pushed content" in _sent_to_model(fake_model)


def test_git_dir_from_the_hook_environment_names_the_repository(repo, tmp_path, model_env, fake_model, capsys):
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    git(decoy, "init", "-q")
    fake_model.text = P1_REVIEW
    env = {**os.environ, "GIT_DIR": str(repo / ".git")}
    assert run_pre_push(decoy, _line("refs/heads/feature", _sha(repo)), env, review=main) == 1
    assert "not set up" not in capsys.readouterr().out
    assert len(fake_model.calls) == 1


def test_separate_git_dir_is_found_from_its_work_tree_and_refused_elsewhere(repo, tmp_path, fake_model):
    detached = tmp_path / "detached-git-dir"
    work_tree = tmp_path / "wt"
    git(tmp_path, "clone", "-q", "--separate-git-dir", str(detached), str(repo), str(work_tree))
    env = {**os.environ, "GIT_DIR": str(detached)}
    deletion = f"(delete) {ZERO} refs/heads/old {'a' * 40}\n"
    assert run_pre_push(work_tree, deletion, env, review=main) == 0
    with pytest.raises(ConfigError, match="cannot find a work tree"):
        run_pre_push(tmp_path, deletion, env, review=main)


def _dotfiles_repo(tmp_path: Path, *, with_policy: bool) -> tuple[Path, Path, str]:
    git_dir = tmp_path / "cfg.git"
    home = tmp_path / "home-like"
    home.mkdir()
    git(tmp_path, "init", "-q", "--bare", str(git_dir))
    env_args = ("--git-dir", str(git_dir), "--work-tree", str(home))
    (home / ".bashrc").write_text("alias ll='ls -l'\n", encoding="utf-8")
    if with_policy:
        (home / ".github" / "codex").mkdir(parents=True)
        (home / ".github" / "codex" / "review-policy.md").write_text("policy\n", encoding="utf-8")
    git(home, *env_args, "add", "-A")
    git(home, *env_args, "commit", "-qm", "dotfiles")
    return git_dir, home, git(home, *env_args, "rev-parse", "HEAD").strip()


def test_dotfiles_repo_without_policy_is_not_blocked(tmp_path, fake_model, capsys):
    git_dir, home, sha = _dotfiles_repo(tmp_path, with_policy=False)
    env = {**os.environ, "GIT_DIR": str(git_dir), "GIT_WORK_TREE": str(home)}
    assert run_pre_push(home, _line("refs/heads/main", sha), env, review=main) == 0
    assert "not set up for Loopkeeper" in capsys.readouterr().out


def test_dotfiles_repo_with_policy_is_blocked_with_a_reason(tmp_path, fake_model):
    git_dir, home, sha = _dotfiles_repo(tmp_path, with_policy=True)
    env = {**os.environ, "GIT_DIR": str(git_dir), "GIT_WORK_TREE": str(home)}
    with pytest.raises(ConfigError, match="dotfiles setup, cannot be gated"):
        run_pre_push(home, _line("refs/heads/topic", sha), env, review=main)


def test_relative_worktree_gitdir_is_resolved_from_the_git_directory(repo, tmp_path):
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", str(linked), "main")
    admin = Path(git(linked, "rev-parse", "--absolute-git-dir").strip())
    os.chmod(admin / "gitdir", 0o644)
    (admin / "gitdir").write_text(os.path.relpath(linked / ".git", admin) + "\n", encoding="utf-8")
    bare, root = git_mod.locate_hook_repo(tmp_path, {**os.environ, "GIT_DIR": str(admin)})
    assert (bare, root) == (False, linked.resolve())


def test_corrupt_run_record_blocks_with_its_path(repo, model_env, fake_model, isolated_env, capsys, monkeypatch):
    fake_model.text = CLEAN_REVIEW
    line = _line("refs/heads/feature", _sha(repo))
    assert _push(repo, line) == 0
    run_json = _state(isolated_env) / "repos" / resolve_repo(repo).repo_id / "runs" / _runs(repo, isolated_env)[0]["run_id"] / "run.json"
    run_json.write_text("{broken", encoding="utf-8")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "stdin", _stdin(line))
    assert main(["hooks", "pre-push"]) == 1
    err = capsys.readouterr().err
    assert "run record is corrupt" in err and str(run_json) in err
