"""Minimal git subprocess helpers for local review."""

from __future__ import annotations

import subprocess
from pathlib import Path

from ..errors import ConfigError


def _run(root: Path, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    if not root.is_dir():
        raise ConfigError(f"not a directory: {root}")
    return subprocess.run(["git", *args], cwd=root, capture_output=True, check=False)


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
