"""End-to-end `loopkeeper local-review` through the CLI with a fake model."""

from __future__ import annotations

import json
import os

import pytest

from loopkeeper.cli import build_parser, main
from loopkeeper.errors import TransportError
from loopkeeper.local.locks import metadata_lock, review_lock
from loopkeeper.local.registry import load_registry, resolve_repo
from loopkeeper.local.runs import list_runs

from loopkeeper.transport import ModelResponse

from .conftest import CLEAN_REVIEW, P1_REVIEW, SECRET_API_KEY, git


def _state(home):
    return home / ".local" / "state" / "loopkeeper"


def test_parser_accepts_js_reference_options():
    args = build_parser().parse_args(
        ["local-review", "--base", "origin/main", "--staged", "--model=gpt-5-mini", "--fail-on-p2", "--dry-run"]
    )
    assert (args.base, args.mode, args.model, args.gate, args.dry_run) == ("origin/main", "staged", "gpt-5-mini", "p2", True)
    assert build_parser().parse_args(["local-review"]).mode == "branch"


def test_fail_on_p1_and_p2_are_mutually_exclusive():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["local-review", "--fail-on-p1", "--fail-on-p2"])


def test_max_diff_bytes_out_of_range_is_config_error(repo, model_env, capsys):
    assert main(["local-review", "--repo", str(repo), "--max-diff-bytes", "0"]) == 2
    assert "between 1 and 100000" in capsys.readouterr().err


def test_review_records_run_and_keeps_environment(repo, model_env, fake_model, isolated_env, capsys):
    before = dict(os.environ)
    assert main(["local-review", "--repo", str(repo), "--committed", "--json"]) == 0
    assert dict(os.environ) == before
    out = json.loads(capsys.readouterr().out)
    run = out["run"]
    assert run["status"] == "complete" and run["valid"] is True
    assert run["counts"] == {"p1": 0, "p2": 1, "p3": 0, "newOrOpen": 1, "resolved": 0}
    assert run["mode"] == "committed" and run["trigger"] == "cli"
    assert run["tree_sha"] and run["base_ref"] == "refs/heads/main"
    assert run["exit_code"] == 0 and run["error"] is None
    info = resolve_repo(repo)
    assert [r["run_id"] for r in list_runs(_state(isolated_env), info.repo_id)] == [run["run_id"]]
    assert info.repo_id in load_registry(_state(isolated_env))
    config = fake_model.calls[0].config
    assert config.api_key == SECRET_API_KEY
    assert fake_model.calls[0].request.max_output_bytes == 50_000
    run_json = (_state(isolated_env) / "repos" / info.repo_id / "runs" / run["run_id"] / "run.json").read_text()
    assert SECRET_API_KEY not in run_json


@pytest.mark.parametrize(
    "flag, review, expected",
    [("--fail-on-p2", None, 5), ("--fail-on-p1", None, 0), ("--fail-on-p1", P1_REVIEW, 5), ("--fail-on-p2", CLEAN_REVIEW, 0)],
)
def test_gate_exit_codes(repo, model_env, fake_model, flag, review, expected):
    if review is not None:
        fake_model.text = review
    assert main(["local-review", "--repo", str(repo), "--committed", flag]) == expected


def test_max_output_bytes_flag_is_signed_and_used(repo, model_env, fake_model):
    assert main(["local-review", "--repo", str(repo), "--committed", "--max-output-bytes", "40000"]) == 0
    assert fake_model.calls[0].request.max_output_bytes == 40_000


def test_dry_run_writes_nothing(repo, model_env, fake_model, isolated_env, capsys):
    assert main(["local-review", "--repo", str(repo), "--committed", "--dry-run"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["key_status"] == "would-create" and result["changed_files"] == ["app.py"]
    assert not _state(isolated_env).exists()
    assert not (isolated_env / ".config" / "loopkeeper" / "local-trust-keys.json").exists()
    assert fake_model.calls == []


def test_dry_run_verifies_signature_when_key_exists(repo, model_env, fake_model, capsys):
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 0
    capsys.readouterr()
    assert main(["local-review", "--repo", str(repo), "--committed", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["key_status"] == "present"


def test_missing_api_key_is_config_error(repo, fake_model, monkeypatch, capsys):
    monkeypatch.setenv("LOOPKEEPER_MODEL", "test-model")
    (repo / ".env").write_text(f"LOOPKEEPER_API_KEY={SECRET_API_KEY}\n", encoding="utf-8")
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 2
    assert "no API key" in capsys.readouterr().err
    assert fake_model.calls == []


def test_transport_failure_writes_redacted_error_record(repo, model_env, fake_model, isolated_env):
    fake_model.error = TransportError(f"upstream refused key {SECRET_API_KEY}")
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 3
    [run] = list_runs(_state(isolated_env), resolve_repo(repo).repo_id)
    assert run["status"] == "error" and run["exit_code"] == 3
    assert SECRET_API_KEY not in run["error"] and "[redacted]" in run["error"]
    assert run["head_sha"] and run["trusted_revision"]


def test_second_review_times_out_while_first_holds_lock(repo, model_env, fake_model, isolated_env, capsys):
    info = resolve_repo(repo)
    with review_lock(_state(isolated_env), info.repo_id, timeout=1):
        assert main(["local-review", "--repo", str(repo), "--committed", "--lock-timeout", "0.2"]) == 2
    assert "review lock is busy" in capsys.readouterr().err
    assert fake_model.calls == []


def test_state_dir_inside_work_tree_is_refused(repo, model_env, fake_model, monkeypatch, capsys):
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(repo / ".loopkeeper-state"))
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 2
    assert "outside the reviewed work tree" in capsys.readouterr().err


def test_branch_mode_includes_uncommitted_changes_as_draft(repo, model_env, fake_model, capsys):
    (repo / "app.py").write_text("print('v3')\n", encoding="utf-8")
    assert main(["local-review", "--repo", str(repo), "--json"]) == 0
    run = json.loads(capsys.readouterr().out)["run"]
    assert run["mode"] == "branch" and run["tree_sha"] is None


def test_metadata_lock_is_free_during_model_call(repo, model_env, isolated_env, monkeypatch):
    """Spec 5.6a: only the review lock is held across the model call."""
    seen = []

    def _fake(request, config, opener=None):
        with metadata_lock(_state(isolated_env), timeout=0):
            seen.append("metadata lock acquired")
        return ModelResponse(text=CLEAN_REVIEW, raw_bytes=b"raw", truncated=False, request_id="test")

    monkeypatch.setattr("loopkeeper.transport.request_model", _fake)
    assert main(["local-review", "--repo", str(repo), "--committed"]) == 0
    assert seen == ["metadata lock acquired"]


def test_local_review_advances_an_attached_session(repo, model_env, fake_model, isolated_env, capsys):
    from loopkeeper.local.sessions import load_session, start_session

    info = resolve_repo(repo)
    head = git(repo, "rev-parse", "HEAD").strip()
    session = start_session(_state(isolated_env), info, "feature", head)
    fake_model.text = CLEAN_REVIEW
    assert main(
        ["local-review", "--repo", str(repo), "--committed", "--session", session.session_id, "--json"]
    ) == 0
    capsys.readouterr()
    updated = load_session(_state(isolated_env), info.repo_id, session.session_id)
    assert updated.round_count == 1
    assert updated.state == "running"


def test_paused_session_requires_explicit_resume_before_review(repo, model_env, fake_model, isolated_env, capsys):
    from loopkeeper.local.sessions import append_round, load_session, resume_session, start_session

    info = resolve_repo(repo)
    head = git(repo, "rev-parse", "HEAD").strip()
    session = start_session(_state(isolated_env), info, "feature", head)
    for _ in range(5):
        append_round(_state(isolated_env), info.repo_id, session.session_id, open_p1=False, unverifiable=False)
    assert load_session(_state(isolated_env), info.repo_id, session.session_id).state == "paused"

    assert main(
        ["local-review", "--repo", str(repo), "--committed", "--session", session.session_id, "--json"]
    ) == 2
    assert "not accepting reviews (paused)" in capsys.readouterr().err
    assert fake_model.calls == []

    resume_session(_state(isolated_env), info.repo_id, session.session_id)
    fake_model.text = CLEAN_REVIEW
    assert main(
        ["local-review", "--repo", str(repo), "--committed", "--session", session.session_id, "--json"]
    ) == 0
