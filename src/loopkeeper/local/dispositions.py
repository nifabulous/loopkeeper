"""User annotations for local-review findings.

Dispositions are deliberately detached from review authority. They are keyed by
the finding identity ``(id, file, category)`` and are never read by prompt
memory, history, the gate, or the arbiter.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..errors import ConfigError, TrustError
from ..schema import is_identity_slug, parse_trailer
from ..types import Trailer
from .locks import metadata_lock
from .paths import (
    MAX_JSON_BYTES,
    atomic_write_text,
    check_regular_file,
    dump_json,
    load_json_strict,
    reject_inside_work_tree,
    state_dir,
)
from .registry import resolve_repo
from .runs import RUN_ID_RE, list_run_entries

DISPOSITIONS_SCHEMA = 1
DISPOSITIONS_FIELDS = frozenset(
    {"id", "file", "cat", "disposition", "run_id", "head_sha", "note", "at"}
)
DISPOSITION_VALUES = ("fixed", "accepted-risk", "false-positive")
MAX_NOTE_BYTES = 2_000
MAX_REVIEW_BYTES = 1_000_000
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class Disposition:
    finding_id: str
    file: str
    category: str
    disposition: str
    run_id: str
    head_sha: str
    note: str
    at: str

    def key(self) -> str:
        return _identity_key(self.finding_id, self.file, self.category)

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.finding_id,
            "file": self.file,
            "cat": self.category,
            "disposition": self.disposition,
            "run_id": self.run_id,
            "head_sha": self.head_sha,
            "note": self.note,
            "at": self.at,
        }


def _store_path(state: Path, repo_id: str) -> Path:
    return state / "repos" / repo_id / "dispositions.json"


def _identity_key(finding_id: str, file: str, category: str) -> str:
    return json.dumps([finding_id, file, category], ensure_ascii=False, separators=(",", ":"))


def _check_note(note: object) -> str:
    if not isinstance(note, str):
        raise ConfigError("disposition note must be text")
    if len(note.encode("utf-8")) > MAX_NOTE_BYTES:
        raise ConfigError(f"disposition note must be at most {MAX_NOTE_BYTES:,} UTF-8 bytes")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in note):
        raise ConfigError("disposition note must not contain control characters")
    return note


def _check_identity(finding_id: object, file: object, category: object) -> tuple[str, str, str]:
    if not is_identity_slug(finding_id):
        raise ConfigError(f"disposition has invalid finding_id: {finding_id!r}")
    if (
        not isinstance(file, str)
        or not file
        or len(file) > 256
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in file)
    ):
        raise ConfigError(f"disposition has invalid file: {file!r}")
    if any(marker in file for marker in ("<", ">", "`", "{", "}", "--")):
        raise ConfigError(f"disposition has invalid file: {file!r}")
    if not is_identity_slug(category):
        raise ConfigError(f"disposition has invalid category: {category!r}")
    return str(finding_id), file, str(category)


def _parse_timestamp(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError("disposition has invalid timestamp")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ConfigError(f"disposition has invalid timestamp: {value!r}") from None
    if parsed.tzinfo is None:
        raise ConfigError(f"disposition timestamp must include a timezone: {value!r}")
    return value


def _parse_disposition(raw: object, path: Path) -> Disposition:
    if not isinstance(raw, dict) or set(raw) != DISPOSITIONS_FIELDS:
        raise ConfigError(f"dispositions is corrupt (bad entry): {path}")
    finding_id, file, category = _check_identity(raw["id"], raw["file"], raw["cat"])
    disposition = raw["disposition"]
    if disposition not in DISPOSITION_VALUES:
        raise ConfigError(f"dispositions is corrupt (bad disposition): {path}")
    run_id = raw["run_id"]
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ConfigError(f"dispositions is corrupt (bad run_id): {path}")
    head_sha = raw["head_sha"]
    if not isinstance(head_sha, str) or not _SHA_RE.fullmatch(head_sha):
        raise ConfigError(f"dispositions is corrupt (bad head_sha): {path}")
    note = _check_note(raw["note"])
    at = _parse_timestamp(raw["at"])
    value = Disposition(finding_id, file, category, disposition, run_id, head_sha, note, at)
    return value


def _load_store(state: Path, repo_id: str) -> dict[str, Disposition]:
    path = _store_path(state, repo_id)
    if not path.exists() and not path.is_symlink():
        return {}
    data = load_json_strict(path, "dispositions")
    if not isinstance(data, dict) or set(data) != {"schema", "dispositions"} or data["schema"] != DISPOSITIONS_SCHEMA:
        raise ConfigError(f"dispositions is corrupt (expected schema {DISPOSITIONS_SCHEMA}): {path}")
    raw_entries = data["dispositions"]
    if not isinstance(raw_entries, dict):
        raise ConfigError(f"dispositions is corrupt (dispositions must be an object): {path}")
    parsed: dict[str, Disposition] = {}
    for key, raw in raw_entries.items():
        if not isinstance(key, str):
            raise ConfigError(f"dispositions is corrupt (non-string key): {path}")
        value = _parse_disposition(raw, path)
        if key != value.key():
            raise ConfigError(f"dispositions is corrupt (key does not match entry): {path}")
        if key in parsed:
            raise ConfigError(f"dispositions is corrupt (duplicate key): {path}")
        parsed[key] = value
    return parsed


def load_dispositions(state: Path, repo_id: str) -> tuple[Disposition, ...]:
    """Read annotations without taking a lock; writers replace atomically."""
    values = _load_store(state, repo_id).values()
    return tuple(sorted(values, key=lambda item: (item.file, item.category, item.finding_id)))


def _save_store(state: Path, repo_id: str, values: dict[str, Disposition]) -> None:
    path = _store_path(state, repo_id)
    payload = {
        "schema": DISPOSITIONS_SCHEMA,
        "dispositions": {key: values[key].to_dict() for key in sorted(values)},
    }
    encoded = dump_json(payload)
    if len(encoded.encode("utf-8")) > MAX_JSON_BYTES:
        raise ConfigError(f"dispositions is too large: {path}")
    atomic_write_text(path, encoded)


def mark_disposition(state: Path, repo_id: str, value: Disposition) -> None:
    """Replace one annotation while holding the metadata lock."""
    if not isinstance(value, Disposition):
        raise TypeError("value must be a Disposition")
    # Validate before acquiring the lock so malformed values cannot be written.
    _parse_disposition(value.to_dict(), _store_path(state, repo_id))
    with metadata_lock(state):
        values = _load_store(state, repo_id)
        values[value.key()] = value
        _save_store(state, repo_id, values)


def list_dispositions(state: Path, repo_id: str) -> tuple[Disposition, ...]:
    return load_dispositions(state, repo_id)


def select_finding(
    state: Path,
    repo_id: str,
    run_id: str,
    finding_id: str,
    file: str | None = None,
    category: str | None = None,
) -> tuple[str, str, str, str]:
    """Select one finding from a completed run using the CLI's identity rules."""
    return _select_finding(state, repo_id, run_id, finding_id, file, category)


def mark_finding_disposition(
    state: Path,
    repo_id: str,
    run_id: str,
    finding_id: str,
    disposition: str,
    note: str,
    *,
    file: str | None = None,
    category: str | None = None,
) -> Disposition:
    """Record a human annotation after selecting the finding from its run."""
    if disposition not in DISPOSITION_VALUES:
        raise ConfigError(f"unknown disposition {disposition!r}")
    selected_id, selected_file, selected_category, head_sha = _select_finding(
        state, repo_id, run_id, finding_id, file, category
    )
    value = Disposition(
        finding_id=selected_id,
        file=selected_file,
        category=selected_category,
        disposition=disposition,
        run_id=run_id,
        head_sha=head_sha,
        note=_check_note(note),
        at=datetime.now(timezone.utc).strftime(_TS_FORMAT),
    )
    mark_disposition(state, repo_id, value)
    return value


def _run_and_review(state: Path, repo_id: str, run_id: str) -> tuple[Path, dict[str, object], str, Trailer]:
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ConfigError(f"run {run_id!r} is not a valid run ID")
    entries = list_run_entries(state, repo_id)
    matches = [(run_dir, record) for run_dir, record in entries if record.get("run_id") == run_id]
    if not matches:
        raise ConfigError(f"run {run_id} was not found for repository {repo_id}")
    run_dir, record = matches[0]
    if record.get("repo_id") != repo_id:
        raise ConfigError(f"run {run_id} belongs to another repository")
    if record.get("valid") is not True:
        raise ConfigError(f"run {run_id} does not contain a valid review")
    head_sha = record.get("head_sha")
    if not isinstance(head_sha, str) or not _SHA_RE.fullmatch(head_sha):
        raise ConfigError(f"run {run_id} has no usable head SHA")
    review_path = run_dir / "review.md"
    check_regular_file(review_path, "review output")
    data = review_path.read_bytes()
    if len(data) > MAX_REVIEW_BYTES:
        raise ConfigError(f"review output is larger than {MAX_REVIEW_BYTES} bytes: {review_path}")
    try:
        review = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(f"review output is not UTF-8: {review_path}") from None
    validation = parse_trailer(review)
    if not validation.valid or validation.trailer is None:
        raise ConfigError(f"run {run_id} has no valid finding trailer")
    return run_dir, record, head_sha, validation.trailer


def _select_finding(
    state: Path,
    repo_id: str,
    run_id: str,
    finding_id: str,
    file: str | None,
    category: str | None,
) -> tuple[str, str, str, str]:
    if (file is None) != (category is None):
        raise ConfigError("--file and --category must be supplied together")
    _run_dir, _record, head_sha, trailer = _run_and_review(state, repo_id, run_id)
    matches = [
        (finding.id, finding.file, finding.cat)
        for finding in trailer.findings
        if finding.id == finding_id and (file is None or (finding.file == file and finding.cat == category))
    ]
    if not matches:
        raise ConfigError(f"finding {finding_id!r} was not found in run {run_id}")
    if len(matches) != 1:
        raise ConfigError(f"finding {finding_id!r} has multiple findings in run {run_id}; pass --file and --category")
    selected_id, selected_file, selected_category = matches[0]
    return selected_id, selected_file, selected_category, head_sha


def add_findings_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="findings_command", required=True)
    list_p = sub.add_parser("list", help="list finding annotations")
    list_p.add_argument("--repo", default=None, help="path inside the repository (default: current directory)")
    list_p.add_argument("--json", action="store_true", help="print JSON")
    mark_p = sub.add_parser("mark", help="annotate a finding without changing review authority")
    mark_p.add_argument("--repo", required=True, help="path inside the repository")
    mark_p.add_argument("--run", required=True, help="completed local-review run ID")
    mark_p.add_argument("--finding", required=True, help="finding ID from the run")
    mark_p.add_argument("--file", default=None, help="file when the finding ID is not unique")
    mark_p.add_argument("--category", default=None, help="category when the finding ID is not unique")
    mark_p.add_argument("--as", dest="disposition", choices=DISPOSITION_VALUES, required=True)
    mark_p.add_argument("--note", default="", help=f"annotation note (maximum {MAX_NOTE_BYTES} UTF-8 bytes)")


def cmd_findings(args: argparse.Namespace) -> int:
    try:
        return _findings(args)
    except (ConfigError, TrustError, PermissionError) as exc:
        print(f"findings: {exc}", file=sys.stderr)
        raise


def _findings(args: argparse.Namespace) -> int:
    state = state_dir(os.environ)
    info = resolve_repo(Path(args.repo) if args.repo else Path.cwd())
    state = reject_inside_work_tree(state, info.root, "state directory")
    if args.findings_command == "list":
        values = list_dispositions(state, info.repo_id)
        if args.json:
            print(json.dumps([value.to_dict() for value in values], indent=2, sort_keys=True))
        else:
            for value in values:
                suffix = f" ({value.note})" if value.note else ""
                print(f"{value.finding_id}  {value.file}  {value.category}  {value.disposition}{suffix}")
        return 0
    selected_id, selected_file, selected_category, head_sha = _select_finding(
        state, info.repo_id, args.run, args.finding, args.file, args.category
    )
    note = _check_note(args.note)
    value = Disposition(
        finding_id=selected_id,
        file=selected_file,
        category=selected_category,
        disposition=args.disposition,
        run_id=args.run,
        head_sha=head_sha,
        note=note,
        at=datetime.now(timezone.utc).strftime(_TS_FORMAT),
    )
    mark_disposition(state, info.repo_id, value)
    print(f"marked {selected_id} ({selected_file}, {selected_category}) as {args.disposition} for run {args.run}")
    return 0
