"""Run store: one directory per review, completed by an atomic ``run.json`` (spec 5.4, 5.5, 5.6b, 5.6c)."""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..errors import ConfigError
from .paths import atomic_write_text, dump_json, ensure_private_dir, load_json_strict

# Run record versions this Loopkeeper reads. Version 1 records have no ``config``; versions 2 and 3
# remain readable so intent-aware reviews never strand existing evidence.
RUN_SCHEMA = 3
SUPPORTED_RUN_SCHEMAS = (1, 2, 3)
# A run that failed after the model replied: unlike "error", it may hide a review
# that found problems, so it is never passed over (spec 7.7).
STATUS_ERROR_AFTER_REPLY = "error-after-reply"
# ``<UTC yyyymmddThhmmss[ffffff]Z>-<8 hex>``; other entries in a runs folder are not runs.
RUN_ID_RE = re.compile(r"^\d{8}T\d{6}(?:\d{6})?Z-[0-9a-f]{8}$")
RUN_FIELDS = (
    "schema",
    "run_id",
    "repo_id",
    "slug",
    "trigger",
    "mode",
    "branch",
    "head_sha",
    "tree_sha",
    "base_ref",
    "base_sha",
    "trusted_revision",
    "changed_files",
    "diff_truncated",
    "status",
    "valid",
    "verdict",
    "counts",
    "started_at",
    "finished_at",
    "exit_code",
    "error",
)
# Version 2 adds the effective review configuration and its fingerprint (``config_identity``).
RUN_FIELDS_V2 = (*RUN_FIELDS, "config")
RUN_FIELDS_V3 = RUN_FIELDS_V2
TRIGGERS = ("cli", "hook", "dashboard")
MODES = ("branch", "staged", "committed")
MAX_ERROR_BYTES = 512


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_run_id(now: datetime | None = None) -> str:
    """``<UTC yyyymmddThhmmssffffffZ>-<8 hex>``: microseconds keep same-second runs in order."""
    moment = now or datetime.now(timezone.utc)
    return f"{moment.strftime('%Y%m%dT%H%M%S%fZ')}-{secrets.token_hex(4)}"


def runs_root(state: Path, repo_id: str) -> Path:
    return state / "repos" / repo_id / "runs"


def _id_moment(run_id: str) -> datetime | None:
    stamp = run_id.split("-", 1)[0]
    for fmt in ("%Y%m%dT%H%M%S%fZ", "%Y%m%dT%H%M%SZ"):
        try:
            return datetime.strptime(stamp, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _next_run_id(root: Path) -> str:
    """A run ID that sorts after every existing one, even if the clock stepped back.

    Called under the review lock, so runs of one repository are created one at a
    time and their IDs give their true order (history relies on it).
    """
    candidate = new_run_id()
    existing = sorted(child.name for child in root.iterdir() if RUN_ID_RE.match(child.name))
    if not existing or candidate > existing[-1]:
        return candidate
    newest = _id_moment(existing[-1])
    try:
        assert newest is not None
        return new_run_id(newest + timedelta(microseconds=1))
    except (AssertionError, OverflowError):
        raise ConfigError(f"cannot create a run ID after {root / existing[-1]}; remove that directory") from None


def create_run_dir(state: Path, repo_id: str) -> tuple[str, Path]:
    root = ensure_private_dir(runs_root(state, repo_id))
    for _ in range(100):
        run_id = _next_run_id(root)
        path = root / run_id
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            continue
        return run_id, path
    raise ConfigError(f"could not create a new run directory under {root}")


def run_fields(schema: object) -> tuple[str, ...]:
    """The fields a run record of this version has; ``ValueError`` for a version this Loopkeeper does not know."""
    if schema == 1:
        return RUN_FIELDS
    if schema == 2:
        return RUN_FIELDS_V2
    if schema == 3:
        return RUN_FIELDS_V3
    raise ValueError(f"run record version {schema!r} is not one of {SUPPORTED_RUN_SCHEMAS}")


def write_run_record(run_dir: Path, record: Mapping[str, object]) -> None:
    """Write ``run.json`` last and atomically; its presence marks the run complete.

    Loopkeeper writes version 3 (``RUN_SCHEMA``). Versions 1 and 2 remain readable.
    """
    expected = run_fields(record.get("schema"))
    missing = [name for name in expected if name not in record]
    extra = sorted(set(record) - set(expected))
    if missing or extra:
        raise ValueError(f"run record fields wrong: missing {missing}, unexpected {extra}")
    if record["schema"] in (2, 3):  # never write a record that read_run_record would call corrupt
        from .config_identity import check_config_record

        check_config_record(record["config"])
    atomic_write_text(run_dir / "run.json", dump_json(dict(record)))


def read_run_record(path: Path) -> dict[str, object]:
    """Read ``run.json`` of version 1 or 2; a version this Loopkeeper does not know, or a record whose
    fields or ``config`` are wrong, is an error naming the file."""
    data = load_json_strict(path, "run record")
    schema = data.get("schema") if isinstance(data, dict) else None
    if type(schema) is int and schema not in SUPPORTED_RUN_SCHEMAS:  # noqa: E721 - a bool is not a version
        raise ConfigError(
            f"unsupported run record version {schema} (this Loopkeeper reads versions "
            f"{', '.join(str(v) for v in SUPPORTED_RUN_SCHEMAS)}; upgrade it): {path}"
        )
    if type(schema) is not int or set(data) != set(run_fields(schema)):  # noqa: E721
        raise ConfigError(f"run record is corrupt (unexpected fields or schema): {path}")
    if schema in (2, 3):
        from .config_identity import check_config_record

        try:
            check_config_record(data["config"])
        except ValueError as exc:
            raise ConfigError(f"run record is corrupt ({exc}): {path}") from None
    return data


def list_run_entries(state: Path, repo_id: str) -> list[tuple[Path, dict[str, object]]]:
    """Each completed run's directory and record, oldest first. Takes no lock; skips incomplete runs."""
    root = runs_root(state, repo_id)
    if not root.is_dir():
        return []
    entries: list[tuple[Path, dict[str, object]]] = []
    for child in sorted(root.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        record_path = child / "run.json"
        if not record_path.exists() and not record_path.is_symlink():
            continue
        entries.append((child, read_run_record(record_path)))
    return entries


def list_runs(state: Path, repo_id: str) -> list[dict[str, object]]:
    """All completed runs, oldest first. Takes no lock; skips incomplete runs."""
    return [record for _, record in list_run_entries(state, repo_id)]


def redact_error(message: object, secret_values: Iterable[str | None]) -> str:
    """Replace each secret with ``[redacted]`` and cap at 512 UTF-8 bytes."""
    text = str(message)
    for value in secret_values:
        if value:
            text = text.replace(value, "[redacted]")
    return text.encode("utf-8")[:MAX_ERROR_BYTES].decode("utf-8", errors="ignore")
