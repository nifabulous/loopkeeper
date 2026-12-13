"""Run store: one directory per review, completed by an atomic ``run.json`` (spec 5.4, 5.5, 5.6b, 5.6c)."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import sys
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..errors import ConfigError
from .locks import METADATA_LOCK_TIMEOUT, metadata_lock, review_lock
from .paths import atomic_write_text, dump_json, ensure_private_dir, load_json_strict, reject_inside_work_tree, state_dir

# Run record versions this Loopkeeper reads. Version 1 records have no ``config``; versions 2 and 3
# remain readable so intent-aware reviews never strand existing evidence.
RUN_SCHEMA = 5
SUPPORTED_RUN_SCHEMAS = (1, 2, 3, 4, 5)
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
RUN_FIELDS_V4 = (*RUN_FIELDS_V3, "usage")
RUN_FIELDS_V5 = (*RUN_FIELDS_V4, "cost_usd_micros")
TRIGGERS = ("cli", "hook", "dashboard")
MODES = ("branch", "staged", "committed")
MAX_ERROR_BYTES = 512
MAX_USAGE_TOKENS = 1_000_000_000
MAX_COST_USD_MICROS = 1_000_000_000_000_000
DEFAULT_PRUNE_OLDER_THAN_DAYS = 30
DEFAULT_PRUNE_KEEP = 1
MAX_PRUNE_OLDER_THAN_DAYS = 36_500
MAX_PRUNE_OLDER_THAN_SECONDS = MAX_PRUNE_OLDER_THAN_DAYS * 24 * 60 * 60
_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
PRUNABLE_RUN_STATUSES = frozenset({"error", STATUS_ERROR_AFTER_REPLY, "complete", "UNVERIFIABLE", "MALFORMED-TRAILER"})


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
    if schema == 4:
        return RUN_FIELDS_V4
    if schema == 5:
        return RUN_FIELDS_V5
    raise ValueError(f"run record version {schema!r} is not one of {SUPPORTED_RUN_SCHEMAS}")


def _validate_usage(value: object, path: Path) -> None:
    if value is None:
        return
    if not isinstance(value, dict) or set(value) != {"input_tokens", "output_tokens", "total_tokens"}:
        raise ConfigError(f"run record is corrupt (usage): {path}")
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        token_count = value[key]
        if (
            not isinstance(token_count, int)
            or isinstance(token_count, bool)
            or token_count < 0
            or token_count > MAX_USAGE_TOKENS
        ):
            raise ConfigError(f"run record is corrupt (usage {key}): {path}")
    if value["total_tokens"] != value["input_tokens"] + value["output_tokens"]:
        raise ConfigError(f"run record is corrupt (usage total_tokens): {path}")


def write_run_record(run_dir: Path, record: Mapping[str, object]) -> None:
    """Write ``run.json`` last and atomically; its presence marks the run complete.

    Loopkeeper writes version 3 (``RUN_SCHEMA``). Versions 1 and 2 remain readable.
    """
    expected = run_fields(record.get("schema"))
    missing = [name for name in expected if name not in record]
    extra = sorted(set(record) - set(expected))
    if missing or extra:
        raise ValueError(f"run record fields wrong: missing {missing}, unexpected {extra}")
    if record["schema"] in (2, 3, 4, 5):  # never write a record that read_run_record would call corrupt
        from .config_identity import check_config_record

        check_config_record(record["config"])
    if record["schema"] == 4:
        _validate_usage(record["usage"], run_dir / "run.json")
    if record["schema"] == 5:
        _validate_usage(record["usage"], run_dir / "run.json")
        cost = record["cost_usd_micros"]
        if cost is not None and (
            not isinstance(cost, int) or isinstance(cost, bool) or cost < 0 or cost > MAX_COST_USD_MICROS
        ):
            raise ValueError(f"run record cost_usd_micros is invalid: {run_dir / 'run.json'}")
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
    if schema in (2, 3, 4, 5):
        from .config_identity import check_config_record

        try:
            check_config_record(data["config"])
        except ValueError as exc:
            raise ConfigError(f"run record is corrupt ({exc}): {path}") from None
    if schema == 4:
        _validate_usage(data["usage"], path)
    if schema == 5:
        _validate_usage(data["usage"], path)
        cost = data["cost_usd_micros"]
        if cost is not None and (
            not isinstance(cost, int) or isinstance(cost, bool) or cost < 0 or cost > MAX_COST_USD_MICROS
        ):
            raise ConfigError(f"run record is corrupt (cost_usd_micros): {path}")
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


def _finished_at(record: Mapping[str, object], path: Path) -> datetime:
    value = record.get("finished_at")
    if not isinstance(value, str):
        raise ConfigError(f"run record has no finished_at timestamp: {path}")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise ConfigError(f"run record has an invalid finished_at timestamp: {path}") from None


def prune_runs(
    state: Path,
    repo_id: str,
    *,
    older_than_seconds: int,
    keep: int = DEFAULT_PRUNE_KEEP,
    dry_run: bool = False,
    lock_timeout: float = METADATA_LOCK_TIMEOUT,
) -> dict[str, object]:
    """Plan or remove old completed run directories under the repository lock.

    The newest ``keep`` completed runs and any run referenced by a finding
    disposition are retained even when they are older than the cutoff. A dry
    run takes the same lock and performs all validation but never deletes.
    """
    if (
        not isinstance(older_than_seconds, int)
        or isinstance(older_than_seconds, bool)
        or older_than_seconds < 0
        or older_than_seconds > MAX_PRUNE_OLDER_THAN_SECONDS
    ):
        raise ConfigError(f"--older-than must be an integer from 0 to {MAX_PRUNE_OLDER_THAN_DAYS} days")
    if not isinstance(keep, int) or isinstance(keep, bool) or keep < 0:
        raise ConfigError("--keep must be a non-negative integer")
    if not isinstance(lock_timeout, (int, float)) or isinstance(lock_timeout, bool) or lock_timeout < 0:
        raise ConfigError("--lock-timeout must be a non-negative number")

    try:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)
    except OverflowError:
        raise ConfigError("--older-than is outside the supported date range") from None
    root = runs_root(state, repo_id)
    with review_lock(state, repo_id, float(lock_timeout)):
        if not root.exists() and not root.is_symlink():
            return {"dry_run": dry_run, "cutoff": cutoff.strftime(_TS_FORMAT), "candidates": [], "pruned": 0}
        if root.is_symlink() or not root.is_dir():
            raise ConfigError(f"run state is not a directory: {root}")

        entries: list[tuple[Path, dict[str, object], datetime]] = []
        for directory in sorted(root.iterdir(), key=lambda path: path.name):
            if directory.is_symlink() or not directory.is_dir() or not RUN_ID_RE.fullmatch(directory.name):
                continue
            record_path = directory / "run.json"
            if not record_path.exists() and not record_path.is_symlink():
                # An interrupted review has no completed record and is never pruned.
                continue
            record = read_run_record(record_path)
            if record.get("run_id") != directory.name or record.get("repo_id") != repo_id:
                raise ConfigError(f"run record identity does not match its directory: {record_path}")
            if record.get("status") not in PRUNABLE_RUN_STATUSES:
                raise ConfigError(f"run record is not a completed run: {record_path}")
            entries.append((directory, record, _finished_at(record, record_path)))

        entries.sort(key=lambda item: (item[2], str(item[1]["run_id"])))

        # Dispositions are written under the metadata lock. Hold it while
        # selecting and deleting so a concurrent annotation cannot reference a
        # run after we have decided it is safe to remove.
        with metadata_lock(state, float(lock_timeout)):
            protected = {str(record["run_id"]) for _path, record, _finished in entries[-keep:]} if keep else set()
            from .dispositions import load_dispositions

            protected.update(item.run_id for item in load_dispositions(state, repo_id))
            candidates: list[dict[str, object]] = []
            directories: list[Path] = []
            for directory, record, finished in entries:
                run_id = str(record["run_id"])
                if run_id in protected or finished >= cutoff:
                    continue
                candidates.append(
                    {
                        "run_id": run_id,
                        "finished_at": record["finished_at"],
                        "branch": record.get("branch"),
                        "head_sha": record.get("head_sha"),
                        "status": record.get("status"),
                    }
                )
                directories.append(directory)

            if not dry_run:
                for directory in directories:
                    if directory.is_symlink() or not directory.is_dir():
                        raise ConfigError(f"run directory changed while pruning: {directory}")
                    shutil.rmtree(directory)
            return {
                "dry_run": dry_run,
                "cutoff": cutoff.strftime(_TS_FORMAT),
                "candidates": candidates,
                "pruned": 0 if dry_run else len(candidates),
            }


def add_runs_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="runs_command", required=True)
    prune = sub.add_parser("prune", help="remove old completed local-review runs")
    prune.add_argument("--repo", default=None, help="path inside the repository (default: current directory)")
    prune.add_argument(
        "--older-than",
        type=int,
        default=DEFAULT_PRUNE_OLDER_THAN_DAYS,
        metavar="DAYS",
        help=f"consider completed runs older than DAYS (0-{MAX_PRUNE_OLDER_THAN_DAYS}; default: {DEFAULT_PRUNE_OLDER_THAN_DAYS})",
    )
    prune.add_argument(
        "--keep",
        type=int,
        default=DEFAULT_PRUNE_KEEP,
        metavar="N",
        help=f"always retain the newest N completed runs (default: {DEFAULT_PRUNE_KEEP})",
    )
    prune.add_argument("--lock-timeout", type=float, default=METADATA_LOCK_TIMEOUT)
    prune.add_argument("--dry-run", action="store_true", help="report candidates without deleting")
    prune.add_argument("--yes", action="store_true", help="confirm deletion without an interactive prompt")
    prune.add_argument("--json", action="store_true")


def _print_prune(result: dict[str, object], *, slug: str, json_output: bool) -> None:
    if json_output:
        print(json.dumps(result, indent=2, sort_keys=True))
        return
    if result.get("cancelled"):
        print(f"prune cancelled for {slug}")
        return
    candidates = result.get("candidates", [])
    count = len(candidates) if isinstance(candidates, list) else 0
    verb = "would prune" if result.get("dry_run") else "pruned"
    print(f"{verb} {count} run(s) for {slug}")
    if isinstance(candidates, list):
        for item in candidates:
            if isinstance(item, dict):
                print(f"  {item.get('run_id')}  {item.get('finished_at')}  {item.get('status')}")


def cmd_runs(args: argparse.Namespace) -> int:
    try:
        return _runs(args)
    except ConfigError as exc:
        print(f"runs: {exc}", file=sys.stderr)
        raise


def _runs(args: argparse.Namespace) -> int:
    if args.runs_command != "prune":
        raise ConfigError(f"unsupported runs command: {args.runs_command}")
    if args.older_than < 0:
        raise ConfigError("--older-than must be a non-negative integer")
    if args.keep < 0:
        raise ConfigError("--keep must be a non-negative integer")
    if args.lock_timeout < 0:
        raise ConfigError("--lock-timeout must be non-negative")
    from .registry import resolve_repo

    info = resolve_repo(Path(args.repo) if args.repo else Path.cwd())
    state = reject_inside_work_tree(state_dir(os.environ), info.root, "state directory")
    seconds = args.older_than * 24 * 60 * 60
    plan = prune_runs(
        state,
        info.repo_id,
        older_than_seconds=seconds,
        keep=args.keep,
        dry_run=True,
        lock_timeout=args.lock_timeout,
    )
    if args.dry_run or not plan["candidates"]:
        _print_prune(plan, slug=info.slug, json_output=args.json)
        return 0
    if not args.yes:
        if not os.isatty(0):
            raise ConfigError("runs prune requires --yes when stdin is not interactive")
        print(f"Prune {len(plan['candidates'])} run(s) for {info.slug}? [y/N] ", file=sys.stderr, end="", flush=True)
        answer = input()
        if answer.strip().lower() not in {"y", "yes"}:
            plan["cancelled"] = True
            plan["pruned"] = 0
            _print_prune(plan, slug=info.slug, json_output=args.json)
            return 0
    result = prune_runs(
        state,
        info.repo_id,
        older_than_seconds=seconds,
        keep=args.keep,
        dry_run=False,
        lock_timeout=args.lock_timeout,
    )
    _print_prune(result, slug=info.slug, json_output=args.json)
    return 0


def redact_error(message: object, secret_values: Iterable[str | None]) -> str:
    """Replace each secret with ``[redacted]`` and cap at 512 UTF-8 bytes."""
    text = str(message)
    for value in secret_values:
        if value:
            text = text.replace(value, "[redacted]")
    return text.encode("utf-8")[:MAX_ERROR_BYTES].decode("utf-8", errors="ignore")
