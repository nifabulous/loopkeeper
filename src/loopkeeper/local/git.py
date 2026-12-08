"""Minimal git subprocess helpers for local review."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from ..errors import ConfigError


# Set by git for hooks (a pre-push hook in a linked worktree gets GIT_DIR); they
# would make git ignore ``cwd`` and read another repository's HEAD and index.
_LOCATION_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_EXTERNAL_DIFF",
    "GIT_DIFF_OPTS",
)


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    for name in _LOCATION_ENV:
        env.pop(name, None)
    return env


def _run(root: Path, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    if not root.is_dir():
        raise ConfigError(f"not a directory: {root}")
    return subprocess.run(["git", *args], cwd=root, env=_git_env(), capture_output=True, check=False)


def run_git_bytes(root: Path, args: list[str]) -> bytes:
    proc = _run(root, args)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise ConfigError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout


def run_git(root: Path, args: list[str], *, allow_failure: bool = False) -> str | None:
    """Run git and return stdout as text; on failure raise, or return None if allowed."""
    proc = _run(root, args)
    if proc.returncode != 0:
        if allow_failure:
            return None
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise ConfigError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout.decode("utf-8", errors="replace")
