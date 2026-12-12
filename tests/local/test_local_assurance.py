"""Shared assurance summaries combine local evidence without adding authority."""

from __future__ import annotations

import json
import os
import subprocess

from loopkeeper.cli import main
from loopkeeper.local.assurance import build_assurance_summary
from loopkeeper.local.registry import resolve_repo
from loopkeeper.local.runs import create_run_dir
from loopkeeper.local.sessions import start_session


def _state(tmp_path):
    state = tmp_path / "state"
    os.environ["LOOPKEEPER_STATE_DIR"] = str(state)
    return state


def test_assurance_without_a_review_is_explicitly_missing(repo, isolated_env, tmp_path):
    summary = build_assurance_summary(repo, _state(tmp_path))
    data = summary.to_dict()
    assert data["freshness"] == "missing"
    assert data["arbiter"] is None
    assert data["next_action"] == "run a committed local review"
    assert "unknown" not in json.dumps(data).lower()


def test_assurance_summary_reads_review_gate_arbiter_and_session(repo, isolated_env, tmp_path, model_env, fake_model):
    state = _state(tmp_path)
    fake_model.text = 'No issues.\n\n<!-- loopkeeper-verdict: {"schema":2,"verdict":"CLEAN","findings":[]} -->'
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) == 0
    info = resolve_repo(repo)
    start_session(state, info, "feature", subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip())
    data = build_assurance_summary(repo, state).to_dict()
    assert data["freshness"] == "current"
    assert data["gate"]["valid"] is True
    assert data["arbiter"] is not None
    assert data["findings"] == []
    assert data["session"]["state"] == "running"
    assert data["next_action"]


def test_assurance_cli_returns_json(repo, isolated_env, tmp_path, capsys):
    _state(tmp_path)
    assert main(["assurance", "--repo", str(repo), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["repo"] == "local/repo"
    assert {"freshness", "coverage", "findings", "arbiter", "gate", "next_action"} <= set(data)


def test_assurance_missing_review_artifact_is_reported_not_raised(repo, isolated_env, tmp_path):
    from loopkeeper.local.assurance import _run_findings

    state = _state(tmp_path)
    info = resolve_repo(repo)
    _run_id, run_dir = create_run_dir(state, info.repo_id)
    findings, artifact = _run_findings(run_dir)
    assert findings == ()
    assert artifact["status"] == "missing"


def test_assurance_oversized_review_artifact_is_bounded(repo, isolated_env, tmp_path):
    from loopkeeper.local.assurance import MAX_ASSURANCE_REVIEW_BYTES, _run_findings

    state = _state(tmp_path)
    info = resolve_repo(repo)
    _run_id, run_dir = create_run_dir(state, info.repo_id)
    (run_dir / "review.md").write_bytes(b"x" * (MAX_ASSURANCE_REVIEW_BYTES + 1))
    findings, artifact = _run_findings(run_dir)
    assert findings == ()
    assert artifact["status"] == "unavailable"
