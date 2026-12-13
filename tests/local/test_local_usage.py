"""Model usage is carried into new local run records without rewriting old ones."""

from __future__ import annotations

import json

import pytest

from loopkeeper.cli import main
from loopkeeper.local.registry import resolve_repo
from loopkeeper.local.runs import list_runs, runs_root
from loopkeeper.errors import ConfigError
from loopkeeper.transport import ModelResponse


def test_local_review_records_bounded_model_usage(repo, model_env, fake_model, isolated_env, tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    fake_model.text = 'No issues.\n\n<!-- loopkeeper-verdict: {"schema":2,"verdict":"CLEAN","findings":[]} -->'

    def response_with_usage(request, config, opener=None):
        return ModelResponse(
            text=fake_model.text,
            raw_bytes=b"raw",
            truncated=False,
            request_id="usage-test",
            usage={"input_tokens": 12, "output_tokens": 7, "total_tokens": 19},
        )

    monkeypatch.setattr("loopkeeper.transport.request_model", response_with_usage)
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) == 0
    info = resolve_repo(repo)
    [run] = list_runs(state, info.repo_id)
    assert run["schema"] == 5
    assert run["usage"] == {"input_tokens": 12, "output_tokens": 7, "total_tokens": 19}
    assert run["cost_usd_micros"] is None

    path = runs_root(state, info.repo_id) / run["run_id"] / "run.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["usage"]["total_tokens"] = 100
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ConfigError, match="usage total_tokens"):
        list_runs(state, info.repo_id)
