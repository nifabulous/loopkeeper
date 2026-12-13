"""Bounded, read-only hosted pull-request discovery for the dashboard."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Mapping
from pathlib import Path

from ..errors import ConfigError
from .registry import load_registry, resolve_repo
from .paths import reject_inside_work_tree

MAX_PULLS = 100
MAX_RAW_BYTES = 256 * 1024
COMMAND_TIMEOUT_SECONDS = 5.0
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")


def _unavailable(reason: str) -> dict[str, object]:
    return {"status": "unavailable", "reason": reason[:512], "pulls": []}


def _entry(state: Path, repo_id: str) -> tuple[dict[str, str], Path]:
    entry = load_registry(state).get(repo_id)
    if entry is None:
        raise ConfigError(f"repository {repo_id} is not registered")
    root = resolve_repo(Path(entry["path"])).root
    reject_inside_work_tree(state, root, "state directory")
    return entry, root


def _run_bounded(command: list[str], root: Path, env: Mapping[str, str]) -> tuple[int, bytes, bool, bool]:
    """Run a command while retaining at most ``MAX_RAW_BYTES + 1`` stdout bytes."""
    process = subprocess.Popen(
        command,
        cwd=root,
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    output = bytearray()
    overflow = threading.Event()

    def drain() -> None:
        assert process.stdout is not None
        while True:
            chunk = process.stdout.read(64 * 1024)
            if not chunk:
                return
            if len(output) <= MAX_RAW_BYTES:
                output.extend(chunk[: MAX_RAW_BYTES + 1 - len(output)])
            if len(output) > MAX_RAW_BYTES:
                overflow.set()

    reader = threading.Thread(target=drain, name="loopkeeper-gh-output", daemon=True)
    reader.start()
    deadline = time.monotonic() + COMMAND_TIMEOUT_SECONDS
    timed_out = False
    try:
        while reader.is_alive():
            if overflow.is_set():
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.01)
        if overflow.is_set() or timed_out:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
        else:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
    finally:
        reader.join(timeout=1)
        if process.stdout is not None:
            process.stdout.close()
    return process.returncode, bytes(output), overflow.is_set(), timed_out


def pulls_view(state: Path, repo_id: str, *, env: Mapping[str, str] | None = None) -> dict[str, object]:
    """Return open GitHub PR summaries, or an explicit unavailable state.

    ``gh`` is optional. The dashboard never treats a missing CLI, an
    unauthenticated account, or a malformed response as an empty PR list.
    """
    entry, root = _entry(state, repo_id)
    slug = entry["slug"]
    if not _SLUG_RE.fullmatch(slug):
        return _unavailable("repository is not registered with a GitHub owner/name slug")
    if shutil.which("gh") is None:
        return _unavailable("GitHub CLI (`gh`) is not installed")
    command = [
        "gh",
        "pr",
        "list",
        "--repo",
        slug,
        "--state",
        "open",
        "--limit",
        str(MAX_PULLS),
        "--json",
        "number,title,headRefName,baseRefName,headRefOid,url",
    ]
    try:
        returncode, stdout, overflow, timed_out = _run_bounded(command, root, os.environ if env is None else env)
    except OSError as exc:
        return _unavailable(f"GitHub PR lookup failed: {exc}")
    if timed_out:
        return _unavailable("GitHub PR lookup exceeded the dashboard deadline")
    if overflow or len(stdout) > MAX_RAW_BYTES:
        return _unavailable("GitHub PR response exceeded the dashboard limit")
    try:
        raw = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _unavailable("GitHub PR response was not valid JSON")
    if returncode != 0:
        return _unavailable(f"GitHub PR lookup failed (gh exited {returncode})")
    if not isinstance(raw, list) or len(raw) > MAX_PULLS:
        return _unavailable("GitHub PR response had an invalid shape")
    pulls: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, dict):
            return _unavailable("GitHub PR response had an invalid entry")
        number = item.get("number")
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            return _unavailable("GitHub PR response had an invalid number")
        fields: dict[str, object] = {"number": number}
        for key in ("title", "headRefName", "baseRefName", "headRefOid", "url"):
            value = item.get(key)
            if not isinstance(value, str) or len(value.encode("utf-8")) > 8 * 1024:
                return _unavailable(f"GitHub PR response had an invalid {key}")
            fields[key] = value
        pulls.append(fields)
    return {"status": "available", "reason": "", "pulls": pulls}


__all__ = ["pulls_view"]
