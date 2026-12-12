"""Bounded durable jobs for dashboard actions.

Jobs are deliberately small infrastructure: records are atomic JSON, workers
run outside the HTTP handler, and a handler result is bounded before it is
written. Model-backed actions can use this boundary later without changing the
browser contract.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from ...errors import ConfigError
from ..paths import atomic_write_text, dump_json, ensure_private_dir, load_json_strict

JOB_SCHEMA = 1
JOB_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")
JOB_KINDS = {"arbitrate", "triage", "agent"}
JOB_STATUSES = {"queued", "running", "succeeded", "failed"}
MAX_JOB_INPUT_BYTES = 64 * 1024
MAX_JOB_RESULT_BYTES = 512 * 1024
MAX_JOB_ERROR_BYTES = 512
MAX_PENDING_JOBS = 8
_JOB_FIELDS = frozenset(
    {"schema", "job_id", "repo_id", "kind", "status", "input", "result", "error", "created_at", "started_at", "finished_at"}
)


def _jobs_root(state: Path) -> Path:
    return state / "jobs"


def _job_path(state: Path, job_id: str) -> Path:
    if not JOB_ID_RE.fullmatch(job_id):
        raise ConfigError("invalid job ID")
    return _jobs_root(state) / job_id / "job.json"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_job_id() -> str:
    return f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"


def _check_payload(value: object, label: str, max_bytes: int) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ConfigError(f"job {label} must be an object")
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        raise ConfigError(f"job {label} must be JSON data") from None
    if len(encoded) > max_bytes:
        raise ConfigError(f"job {label} exceeds {max_bytes} bytes")
    return dict(value)


def _validate_record(record: object, path: Path) -> dict[str, object]:
    if not isinstance(record, dict) or set(record) != _JOB_FIELDS:
        raise ConfigError(f"job record is corrupt (unexpected fields): {path}")
    if record["schema"] != JOB_SCHEMA or not isinstance(record["job_id"], str) or not JOB_ID_RE.fullmatch(record["job_id"]):
        raise ConfigError(f"job record is corrupt (identity): {path}")
    if not isinstance(record["repo_id"], str) or not record["repo_id"]:
        raise ConfigError(f"job record is corrupt (repo_id): {path}")
    if record["kind"] not in JOB_KINDS or record["status"] not in JOB_STATUSES:
        raise ConfigError(f"job record is corrupt (kind or status): {path}")
    _check_payload(record["input"], "input", MAX_JOB_INPUT_BYTES)
    if record["result"] is not None:
        _check_payload(record["result"], "result", MAX_JOB_RESULT_BYTES)
    if record["error"] is not None and (not isinstance(record["error"], str) or len(record["error"].encode("utf-8")) > MAX_JOB_ERROR_BYTES):
        raise ConfigError(f"job record is corrupt (error): {path}")
    for field in ("created_at", "started_at", "finished_at"):
        if record[field] is not None and not isinstance(record[field], str):
            raise ConfigError(f"job record is corrupt ({field}): {path}")
    return dict(record)


def create_job(state: Path, repo_id: str, kind: str, input_data: Mapping[str, object]) -> dict[str, object]:
    if not isinstance(repo_id, str) or not repo_id:
        raise ConfigError("job repo_id must be non-empty")
    if kind not in JOB_KINDS:
        raise ConfigError(f"unsupported job kind: {kind}")
    payload = _check_payload(dict(input_data), "input", MAX_JOB_INPUT_BYTES)
    root = ensure_private_dir(_jobs_root(state))
    for _ in range(100):
        job_id = _new_job_id()
        directory = root / job_id
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            continue
        now = _now()
        record = {
            "schema": JOB_SCHEMA,
            "job_id": job_id,
            "repo_id": repo_id,
            "kind": kind,
            "status": "queued",
            "input": payload,
            "result": None,
            "error": None,
            "created_at": now,
            "started_at": None,
            "finished_at": None,
        }
        atomic_write_text(directory / "job.json", dump_json(record))
        return record
    raise ConfigError("could not allocate a dashboard job ID")


def read_job(state: Path, job_id: str) -> dict[str, object]:
    path = _job_path(state, job_id)
    if not path.exists() and not path.is_symlink():
        raise ConfigError("job not found")
    return _validate_record(load_json_strict(path, "job record"), path)


def _update_job(state: Path, job_id: str, **changes: object) -> dict[str, object]:
    path = _job_path(state, job_id)
    record = read_job(state, job_id)
    record.update(changes)
    checked = _validate_record(record, path)
    atomic_write_text(path, dump_json(checked))
    return checked


class JobRunner:
    """Run bounded dashboard jobs outside request-handler threads."""

    def __init__(self, state: Path, *, max_workers: int = 2, max_pending: int = MAX_PENDING_JOBS):
        if not 1 <= max_workers <= 8 or not 1 <= max_pending <= MAX_PENDING_JOBS:
            raise ValueError("job worker limits are outside the supported range")
        self.state = state
        self.max_pending = max_pending
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="loopkeeper-job")
        self._active = 0
        self._lock = threading.Lock()

    def submit(
        self,
        repo_id: str,
        kind: str,
        input_data: Mapping[str, object],
        handler: Callable[[], Mapping[str, object]],
    ) -> dict[str, object]:
        with self._lock:
            if self._active >= self.max_pending:
                raise ConfigError("dashboard job queue is full")
            record = create_job(self.state, repo_id, kind, input_data)
            self._active += 1
        self._executor.submit(self._run, record["job_id"], handler)
        return record

    def _run(self, job_id: str, handler: Callable[[], Mapping[str, object]]) -> None:
        try:
            _update_job(self.state, job_id, status="running", started_at=_now())
            result = _check_payload(handler(), "result", MAX_JOB_RESULT_BYTES)
            _update_job(self.state, job_id, status="succeeded", result=result, finished_at=_now())
        except Exception as exc:
            try:
                _update_job(
                    self.state,
                    job_id,
                    status="failed",
                    error=str(exc).encode("utf-8")[:MAX_JOB_ERROR_BYTES].decode("utf-8", errors="ignore"),
                    finished_at=_now(),
                )
            except Exception:
                pass
        finally:
            with self._lock:
                self._active -= 1

    def shutdown(self, *, wait: bool = True) -> None:
        self._executor.shutdown(wait=wait)


__all__ = ["JobRunner", "create_job", "read_job"]
