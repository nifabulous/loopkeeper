"""Bounded, read-only hosted pull-request discovery for the dashboard."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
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
        completed = subprocess.run(
            command,
            cwd=root,
            env=dict(os.environ if env is None else env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _unavailable(f"GitHub PR lookup failed: {exc}")
    if completed.returncode != 0:
        return _unavailable(f"GitHub PR lookup failed (gh exited {completed.returncode})")
    if len(completed.stdout) > MAX_RAW_BYTES:
        return _unavailable("GitHub PR response exceeded the dashboard limit")
    try:
        raw = json.loads(completed.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _unavailable("GitHub PR response was not valid JSON")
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
