"""Bounded durable jobs for dashboard actions.

Jobs are atomic JSON records. Workers execute handlers in a short-lived forked
process so a wall-clock deadline can terminate a stuck action. A restart
reconciles in-flight records, and the store has cumulative count and byte caps.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import pickle
import re
import secrets
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil

from ...errors import ConfigError
from ..locks import METADATA_LOCK_TIMEOUT, metadata_lock
from ..paths import atomic_write_text, dump_json, ensure_private_dir, load_json_strict

JOB_SCHEMA = 2
JOB_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
JOB_KINDS = {"arbitrate", "triage", "agent", "review"}
JOB_STATUSES = {"queued", "running", "succeeded", "failed"}
MAX_JOB_INPUT_BYTES = 64 * 1024
MAX_JOB_RESULT_BYTES = 512 * 1024
MAX_JOB_ERROR_BYTES = 512
MAX_JOB_RECORDS = 256
MAX_JOB_STORE_BYTES = 16 * 1024 * 1024
MAX_PENDING_JOBS = 8
JOB_DEADLINE_SECONDS = 30.0
MAX_JOB_DEADLINE_SECONDS = 900.0
JOB_RETENTION_SECONDS = 7 * 24 * 60 * 60
_JOB_FIELDS_V1 = frozenset(
    {
        "schema",
        "job_id",
        "repo_id",
        "kind",
        "status",
        "input",
        "result",
        "error",
        "created_at",
        "started_at",
        "finished_at",
    }
)
_JOB_FIELDS = _JOB_FIELDS_V1 | {"request_id"}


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
        encoded_size = 0
        for chunk in json.JSONEncoder(sort_keys=True, separators=(",", ":")).iterencode(value):
            encoded_size += len(chunk.encode("utf-8"))
            if encoded_size > max_bytes:
                raise ConfigError(f"job {label} exceeds {max_bytes} bytes")
    except ConfigError:
        raise
    except (TypeError, ValueError):
        raise ConfigError(f"job {label} must be JSON data") from None
    return dict(value)


def _validate_request_id(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or REQUEST_ID_RE.fullmatch(value) is None:
        raise ConfigError("job request_id is invalid")
    return value


def validate_request_id(value: object) -> str | None:
    """Validate an idempotency key supplied by a dashboard client."""
    return _validate_request_id(value)


def _validate_record(record: object, path: Path) -> dict[str, object]:
    if not isinstance(record, dict) or set(record) not in {_JOB_FIELDS_V1, _JOB_FIELDS}:
        raise ConfigError(f"job record is corrupt (unexpected fields): {path}")
    schema = record.get("schema")
    if schema not in {1, JOB_SCHEMA} or not isinstance(record["job_id"], str) or not JOB_ID_RE.fullmatch(record["job_id"]):
        raise ConfigError(f"job record is corrupt (identity): {path}")
    if schema == 1 and set(record) != _JOB_FIELDS_V1:
        raise ConfigError(f"job record is corrupt (schema fields): {path}")
    if schema == JOB_SCHEMA and set(record) != _JOB_FIELDS:
        raise ConfigError(f"job record is corrupt (schema fields): {path}")
    if schema == JOB_SCHEMA:
        _validate_request_id(record["request_id"])
    if not isinstance(record["repo_id"], str) or not record["repo_id"]:
        raise ConfigError(f"job record is corrupt (repo_id): {path}")
    if record["kind"] not in JOB_KINDS or record["status"] not in JOB_STATUSES:
        raise ConfigError(f"job record is corrupt (kind or status): {path}")
    _check_payload(record["input"], "input", MAX_JOB_INPUT_BYTES)
    if record["result"] is not None:
        _check_payload(record["result"], "result", MAX_JOB_RESULT_BYTES)
    if record["error"] is not None and (
        not isinstance(record["error"], str) or len(record["error"].encode("utf-8")) > MAX_JOB_ERROR_BYTES
    ):
        raise ConfigError(f"job record is corrupt (error): {path}")
    for field in ("created_at", "started_at", "finished_at"):
        if record[field] is not None and not isinstance(record[field], str):
            raise ConfigError(f"job record is corrupt ({field}): {path}")
    return dict(record)


def _bounded_exception_text(exc: BaseException) -> str:
    first = exc.args[0] if exc.args else None
    if isinstance(first, str) and len(first) <= MAX_JOB_ERROR_BYTES:
        try:
            if len(first.encode("utf-8")) <= MAX_JOB_ERROR_BYTES:
                return first
        except UnicodeError:
            pass
    return f"job handler failed ({type(exc).__name__})"


def _job_directories(state: Path, limit: int) -> tuple[list[Path], bool]:
    root = _jobs_root(state)
    if not root.exists() and not root.is_symlink():
        return [], False
    if root.is_symlink() or not root.is_dir():
        raise ConfigError(f"job store is not a directory: {root}")
    candidates: list[Path] = []
    with os.scandir(root) as iterator:
        while len(candidates) < limit + 1:
            try:
                item = next(iterator)
            except StopIteration:
                break
            if item.is_symlink() or not item.is_dir(follow_symlinks=False) or JOB_ID_RE.fullmatch(item.name) is None:
                continue
            candidates.append(Path(item.path))
    candidates.sort(key=lambda path: path.name)
    return candidates, len(candidates) > limit


def _store_usage(state: Path) -> tuple[int, int]:
    directories, truncated = _job_directories(state, MAX_JOB_RECORDS)
    if truncated:
        raise ConfigError("job store record quota is full; remove completed jobs before retrying")
    total = 0
    count = 0
    for directory in directories:
        path = directory / "job.json"
        if not path.exists() and not path.is_symlink():
            continue
        count += 1
        total += path.stat().st_size
    if count >= MAX_JOB_RECORDS or total >= MAX_JOB_STORE_BYTES:
        raise ConfigError("job store quota is full; remove completed jobs before retrying")
    return count, total


def _find_request_job(
    state: Path,
    repo_id: str,
    kind: str,
    input_data: Mapping[str, object],
    request_id: str,
) -> dict[str, object] | None:
    directories, truncated = _job_directories(state, MAX_JOB_RECORDS)
    if truncated:
        raise ConfigError("job idempotency lookup is incomplete; prune completed jobs before retrying")
    payload = dict(input_data)
    for directory in directories:
        path = directory / "job.json"
        if not path.exists() and not path.is_symlink():
            continue
        try:
            record = read_job(state, directory.name)
        except ConfigError as exc:
            raise ConfigError("job idempotency lookup could not verify existing job records") from exc
        if (
            record.get("request_id") == request_id
            and record.get("repo_id") == repo_id
            and record.get("kind") == kind
        ):
            if record.get("input") != payload:
                raise ConfigError("job request_id is already used for different input")
            return record
    return None


def _create_or_get_job(
    state: Path,
    repo_id: str,
    kind: str,
    input_data: Mapping[str, object],
    request_id: str | None = None,
) -> tuple[dict[str, object], bool]:
    if not isinstance(repo_id, str) or not repo_id:
        raise ConfigError("job repo_id must be non-empty")
    if kind not in JOB_KINDS:
        raise ConfigError(f"unsupported job kind: {kind}")
    payload = _check_payload(dict(input_data), "input", MAX_JOB_INPUT_BYTES)
    request_id = _validate_request_id(request_id)
    with metadata_lock(state, METADATA_LOCK_TIMEOUT):
        root = ensure_private_dir(_jobs_root(state))
        if request_id is not None:
            existing = _find_request_job(state, repo_id, kind, payload, request_id)
            if existing is not None:
                return existing, False
        _count, total_bytes = _store_usage(state)
        for _ in range(100):
            job_id = _new_job_id()
            directory = root / job_id
            now = _now()
            record = {
                "schema": JOB_SCHEMA,
                "job_id": job_id,
                "repo_id": repo_id,
                "kind": kind,
                "request_id": request_id,
                "status": "queued",
                "input": payload,
                "result": None,
                "error": None,
                "created_at": now,
                "started_at": None,
                "finished_at": None,
            }
            encoded = dump_json(record)
            if total_bytes + len(encoded.encode("utf-8")) > MAX_JOB_STORE_BYTES:
                raise ConfigError("job store quota is full; remove completed jobs before retrying")
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                continue
            atomic_write_text(directory / "job.json", encoded)
            return record, True
    raise ConfigError("could not allocate a dashboard job ID")


def create_job(
    state: Path,
    repo_id: str,
    kind: str,
    input_data: Mapping[str, object],
    *,
    request_id: str | None = None,
) -> dict[str, object]:
    return _create_or_get_job(state, repo_id, kind, input_data, request_id)[0]


def read_job(state: Path, job_id: str) -> dict[str, object]:
    path = _job_path(state, job_id)
    if not path.exists() and not path.is_symlink():
        raise ConfigError("job not found")
    return _validate_record(load_json_strict(path, "job record"), path)


def prune_jobs(state: Path, *, older_than_seconds: int = JOB_RETENTION_SECONDS) -> int:
    if not isinstance(older_than_seconds, int) or isinstance(older_than_seconds, bool) or older_than_seconds < 0:
        raise ValueError("job retention must be a non-negative integer")
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)
    directories, _truncated = _job_directories(state, MAX_JOB_RECORDS)
    removed = 0
    for directory in directories:
        try:
            record = read_job(state, directory.name)
        except ConfigError:
            continue
        if record["status"] not in {"succeeded", "failed"} or not isinstance(record["finished_at"], str):
            continue
        try:
            finished = datetime.strptime(record["finished_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if finished < cutoff and not directory.is_symlink() and directory.is_dir():
            shutil.rmtree(directory)
            removed += 1
    return removed


def _update_job(state: Path, job_id: str, **changes: object) -> dict[str, object]:
    path = _job_path(state, job_id)
    record = read_job(state, job_id)
    record.update(changes)
    checked = _validate_record(record, path)
    atomic_write_text(path, dump_json(checked))
    return checked


def _reconcile_jobs(state: Path) -> None:
    directories, _truncated = _job_directories(state, MAX_JOB_RECORDS)
    with metadata_lock(state, METADATA_LOCK_TIMEOUT):
        for directory in directories:
            path = directory / "job.json"
            if not path.exists() and not path.is_symlink():
                continue
            try:
                record = read_job(state, directory.name)
            except ConfigError:
                continue
            if record["status"] in {"queued", "running"}:
                _update_job(
                    state,
                    directory.name,
                    status="failed",
                    error="dashboard process restarted before the job completed",
                    finished_at=_now(),
                )


def _process_handler(handler: Callable[[], Mapping[str, object]], connection) -> None:
    try:
        connection.send(("ok", _check_payload(handler(), "result", MAX_JOB_RESULT_BYTES)))
    except BaseException as exc:
        try:
            connection.send(("error", _bounded_exception_text(exc)))
        except Exception:
            pass
    finally:
        connection.close()


def _run_with_deadline(handler: Callable[[], Mapping[str, object]], deadline: float) -> dict[str, object]:
    try:
        pickle.dumps(handler)
    except (TypeError, pickle.PicklingError):
        raise ConfigError("dashboard job handler is not serializable") from None
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe(duplex=False)
    process = context.Process(target=_process_handler, args=(handler, child), daemon=True)
    process.start()
    child.close()
    message_box: list[tuple[str, object]] = []

    def drain_result() -> None:
        try:
            message_box.append(parent.recv())
        except (EOFError, OSError):
            return

    reader = threading.Thread(target=drain_result, name="loopkeeper-job-result", daemon=True)
    reader.start()
    process.join(deadline)
    try:
        if process.is_alive():
            process.terminate()
            process.join(0.2)
            if process.is_alive():
                process.kill()
                process.join(1)
            if process.is_alive():
                raise RuntimeError("job worker could not be terminated after deadline")
            raise TimeoutError(f"job exceeded {deadline:g}s deadline")
        reader.join(1)
        if message_box:
            status, payload = message_box[0]
            if status == "ok":
                return _check_payload(payload, "result", MAX_JOB_RESULT_BYTES)
            raise RuntimeError(str(payload))
        raise RuntimeError("job worker exited without a result")
    finally:
        parent.close()


class JobRunner:
    """Run bounded dashboard jobs outside request-handler threads."""

    def __init__(
        self,
        state: Path,
        *,
        max_workers: int = 2,
        max_pending: int = MAX_PENDING_JOBS,
        job_deadline_seconds: float = JOB_DEADLINE_SECONDS,
    ):
        if not 1 <= max_workers <= 8 or not 1 <= max_pending <= MAX_PENDING_JOBS:
            raise ValueError("job worker limits are outside the supported range")
        if not 0 < job_deadline_seconds <= 300:
            raise ValueError("job deadline is outside the supported range")
        self.state = state
        self.max_pending = max_pending
        self.job_deadline_seconds = job_deadline_seconds
        _reconcile_jobs(state)
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="loopkeeper-job")
        self._active = 0
        self._lock = threading.Lock()

    def submit(
        self,
        repo_id: str,
        kind: str,
        input_data: Mapping[str, object],
        handler: Callable[[], Mapping[str, object]],
        *,
        deadline_seconds: float | None = None,
        request_id: str | None = None,
    ) -> dict[str, object]:
        deadline = self.job_deadline_seconds if deadline_seconds is None else deadline_seconds
        if not isinstance(deadline, (int, float)) or isinstance(deadline, bool) or not 0 < deadline <= MAX_JOB_DEADLINE_SECONDS:
            raise ConfigError("dashboard job deadline is outside the supported range")
        with self._lock:
            if request_id is not None:
                existing = _find_request_job(self.state, repo_id, kind, input_data, request_id)
                if existing is not None:
                    return existing
            if self._active >= self.max_pending:
                raise ConfigError("dashboard job queue is full")
            record, created = _create_or_get_job(self.state, repo_id, kind, input_data, request_id)
            if not created:
                return record
            self._active += 1
        self._executor.submit(self._run, record["job_id"], handler, float(deadline))
        return record

    def _run(self, job_id: str, handler: Callable[[], Mapping[str, object]], deadline: float) -> None:
        try:
            _update_job(self.state, job_id, status="running", started_at=_now())
            result = _run_with_deadline(handler, deadline)
            _update_job(self.state, job_id, status="succeeded", result=result, finished_at=_now())
        except Exception as exc:
            try:
                _update_job(
                    self.state,
                    job_id,
                    status="failed",
                    error=_bounded_exception_text(exc),
                    finished_at=_now(),
                )
            except Exception:
                pass
        finally:
            with self._lock:
                self._active -= 1

    def shutdown(self, *, wait: bool = True) -> None:
        self._executor.shutdown(wait=wait, cancel_futures=not wait)


__all__ = ["JobRunner", "create_job", "prune_jobs", "read_job", "validate_request_id"]
