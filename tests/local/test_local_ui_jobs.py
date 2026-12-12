"""Dashboard jobs are durable, bounded and run outside the HTTP handler."""

from __future__ import annotations

import time

import pytest

from loopkeeper.local.ui.jobs import JobRunner, read_job


def test_job_runner_persists_successful_result(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    runner = JobRunner(state, max_workers=1)
    try:
        submitted = runner.submit("0123456789abcdef", "arbitrate", {"branch": "feature"}, lambda: {"ok": True})
        assert submitted["status"] in {"queued", "running", "succeeded"}
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            record = read_job(state, submitted["job_id"])
            if record["status"] == "succeeded":
                assert record["result"] == {"ok": True}
                break
            time.sleep(0.01)
        else:
            pytest.fail("job did not complete")
    finally:
        runner.shutdown(wait=True)


def test_job_runner_records_bounded_failure(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    runner = JobRunner(state, max_workers=1)
    try:
        submitted = runner.submit("0123456789abcdef", "arbitrate", {}, lambda: (_ for _ in ()).throw(RuntimeError("failed")))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            record = read_job(state, submitted["job_id"])
            if record["status"] == "failed":
                assert record["error"] == "failed"
                break
            time.sleep(0.01)
        else:
            pytest.fail("job did not fail")
    finally:
        runner.shutdown(wait=True)
