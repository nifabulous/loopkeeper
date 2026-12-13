"""Dashboard jobs are durable, bounded and run outside the HTTP handler."""

from __future__ import annotations

import time

import pytest

from loopkeeper.errors import ConfigError
from loopkeeper.local.ui.jobs import MAX_JOB_RESULT_BYTES, JobRunner, create_job, prune_jobs, read_job


def _successful_job():
    return {"ok": True}


def _failed_job():
    raise RuntimeError("failed")


def _slow_job():
    time.sleep(1)


def _large_job():
    return {"text": "x" * (MAX_JOB_RESULT_BYTES - 1024)}


def _oversized_job():
    return {"text": "x" * (MAX_JOB_RESULT_BYTES * 2)}


def test_job_runner_persists_successful_result(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    runner = JobRunner(state, max_workers=1)
    try:
        submitted = runner.submit("0123456789abcdef", "arbitrate", {"branch": "feature"}, _successful_job)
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


def test_review_is_a_supported_dashboard_job_kind(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    record = create_job(state, "0123456789abcdef", "review", {"branch": "feature"})
    assert record["kind"] == "review"


def test_job_runner_reuses_idempotent_submission_and_rejects_changed_input(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    runner = JobRunner(state, max_workers=1)
    try:
        first = runner.submit(
            "0123456789abcdef",
            "review",
            {"branch": "feature"},
            _successful_job,
            request_id="review-request-1",
        )
        second = runner.submit(
            "0123456789abcdef",
            "review",
            {"branch": "feature"},
            _successful_job,
            request_id="review-request-1",
        )
        assert second["job_id"] == first["job_id"]
        with pytest.raises(ConfigError, match="different input"):
            runner.submit(
                "0123456789abcdef",
                "review",
                {"branch": "other"},
                _successful_job,
                request_id="review-request-1",
            )
    finally:
        runner.shutdown(wait=True)


def test_idempotency_lookup_fails_closed_when_scan_is_truncated_or_corrupt(repo, isolated_env, tmp_path, monkeypatch):
    import loopkeeper.local.ui.jobs as jobs

    state = tmp_path / "state"
    first = create_job(state, "0123456789abcdef", "review", {"branch": "feature"}, request_id="known-request")
    monkeypatch.setattr(jobs, "MAX_JOB_RECORDS", 256)
    create_job(state, "0123456789abcdef", "arbitrate", {})
    monkeypatch.setattr(jobs, "MAX_JOB_RECORDS", 1)
    with pytest.raises(ConfigError, match="lookup is incomplete"):
        create_job(state, "0123456789abcdef", "review", {"branch": "feature"}, request_id="new-request")

    monkeypatch.setattr(jobs, "MAX_JOB_RECORDS", 256)
    (state / "jobs" / first["job_id"] / "job.json").write_text("not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="could not verify"):
        create_job(state, "0123456789abcdef", "review", {"branch": "feature"}, request_id="known-request")


def test_job_runner_records_bounded_failure(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    runner = JobRunner(state, max_workers=1)
    try:
        submitted = runner.submit("0123456789abcdef", "arbitrate", {}, _failed_job)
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


def test_runner_reconciles_inflight_job_after_restart(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    submitted = create_job(state, "0123456789abcdef", "arbitrate", {})
    runner = JobRunner(state, max_workers=1)
    try:
        record = read_job(state, submitted["job_id"])
        assert record["status"] == "failed"
        assert "restarted" in record["error"]
    finally:
        runner.shutdown(wait=True)


def test_job_runner_enforces_deadline_and_store_quota(repo, isolated_env, tmp_path, monkeypatch):
    import loopkeeper.local.ui.jobs as jobs

    state = tmp_path / "state"
    runner = JobRunner(state, max_workers=1, job_deadline_seconds=0.05)
    try:
        submitted = runner.submit("0123456789abcdef", "arbitrate", {}, _slow_job)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            record = read_job(state, submitted["job_id"])
            if record["status"] == "failed":
                assert "deadline" in record["error"]
                break
            time.sleep(0.01)
        else:
            pytest.fail("timed-out job did not fail")
    finally:
        runner.shutdown(wait=True)

    quota_state = tmp_path / "quota-state"
    monkeypatch.setattr(jobs, "MAX_JOB_RECORDS", 1)
    create_job(quota_state, "0123456789abcdef", "arbitrate", {})
    with pytest.raises(Exception, match="quota"):
        create_job(quota_state, "0123456789abcdef", "arbitrate", {})

    byte_state = tmp_path / "byte-state"
    first = create_job(byte_state, "0123456789abcdef", "arbitrate", {})
    size = (byte_state / "jobs" / first["job_id"] / "job.json").stat().st_size
    monkeypatch.setattr(jobs, "MAX_JOB_RECORDS", 256)
    monkeypatch.setattr(jobs, "MAX_JOB_STORE_BYTES", size + 1)
    with pytest.raises(Exception, match="quota"):
        create_job(byte_state, "0123456789abcdef", "arbitrate", {})


def test_prune_jobs_removes_only_old_terminal_records(repo, isolated_env, tmp_path):
    import loopkeeper.local.ui.jobs as jobs

    state = tmp_path / "state"
    record = create_job(state, "0123456789abcdef", "arbitrate", {})
    jobs._update_job(
        state,
        record["job_id"],
        status="succeeded",
        result={"ok": True},
        finished_at="2000-01-01T00:00:00Z",
    )
    assert prune_jobs(state, older_than_seconds=0) == 1
    with pytest.raises(Exception, match="not found"):
        read_job(state, record["job_id"])


def test_job_runner_drains_a_large_successful_result(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    runner = JobRunner(state, max_workers=1, job_deadline_seconds=2)
    try:
        submitted = runner.submit("0123456789abcdef", "arbitrate", {}, _large_job)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            record = read_job(state, submitted["job_id"])
            if record["status"] == "succeeded":
                assert len(record["result"]["text"]) == MAX_JOB_RESULT_BYTES - 1024
                break
            if record["status"] == "failed":
                pytest.fail(record["error"])
            time.sleep(0.01)
        else:
            pytest.fail("large-result job did not complete")
    finally:
        runner.shutdown(wait=True)


def test_job_runner_bounds_result_before_ipc(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    runner = JobRunner(state, max_workers=1, job_deadline_seconds=2)
    try:
        submitted = runner.submit("0123456789abcdef", "arbitrate", {}, _oversized_job)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            record = read_job(state, submitted["job_id"])
            if record["status"] == "failed":
                assert "exceeds" in record["error"]
                break
            time.sleep(0.01)
        else:
            pytest.fail("oversized-result job did not fail")
    finally:
        runner.shutdown(wait=True)
