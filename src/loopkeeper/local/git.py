"""Bounded git subprocess helpers for local review.

Every call reads git's stdout through a byte ceiling and kills git once the
ceiling is passed, so a huge diff or file listing is never held in memory in
full. stderr goes to a temporary file and only its start is read.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from ..errors import ConfigError

# Ceiling for git calls whose output is expected to be small (rev-parse,
# ls-tree, cat-file of a size-checked blob). Exceeding it is an error.
DEFAULT_MAX_OUTPUT_BYTES = 4 * 1024 * 1024
_CHUNK = 64 * 1024
_STDERR_DETAIL_BYTES = 300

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


def _stream(root: Path, args: list[str], consume: Callable[[bytes], bool]) -> tuple[int, bool, str]:
    """Run git, passing stdout chunks to *consume* until it returns False.

    Returns ``(returncode, stopped_early, stderr_start)``. When *consume* stops
    the read, git is killed and its return code is not meaningful.
    """
    if not root.is_dir():
        raise ConfigError(f"not a directory: {root}")
    with tempfile.TemporaryFile() as stderr_file:
        proc = subprocess.Popen(
            ["git", *args], cwd=root, env=_git_env(), stdout=subprocess.PIPE, stderr=stderr_file
        )
        assert proc.stdout is not None
        stopped = False
        try:
            while True:
                chunk = proc.stdout.read(_CHUNK)
                if not chunk:
                    break
                if not consume(chunk):
                    stopped = True
                    proc.kill()
                    break
        finally:
            proc.stdout.close()
            returncode = proc.wait()
        stderr_file.seek(0)
        detail = stderr_file.read(_STDERR_DETAIL_BYTES).decode("utf-8", errors="replace").strip()
    return returncode, stopped, detail


def run_git_capped(
    root: Path, args: list[str], max_bytes: int, *, allow_failure: bool = False
) -> tuple[bytes | None, bool]:
    """Read at most *max_bytes* of stdout. Returns ``(data, truncated)``.

    Past the cap git is killed and ``truncated`` is True; the caller decides
    whether that is an error or truncated evidence. A git failure raises, or with
    *allow_failure* returns ``(None, False)``.
    """
    buffer = bytearray()

    def consume(chunk: bytes) -> bool:
        buffer.extend(chunk)
        return len(buffer) <= max_bytes

    returncode, truncated, detail = _stream(root, args, consume)
    if truncated:
        return bytes(buffer[:max_bytes]), True
    if returncode != 0:
        if allow_failure:
            return None, False
        raise ConfigError(f"git {' '.join(args)} failed: {detail}")
    return bytes(buffer), False


def stream_git(root: Path, args: list[str], sink: Callable[[bytes], None]) -> None:
    """Feed all of stdout to *sink* in chunks (for hashing), without holding it."""

    def consume(chunk: bytes) -> bool:
        sink(chunk)
        return True

    returncode, _, detail = _stream(root, args, consume)
    if returncode != 0:
        raise ConfigError(f"git {' '.join(args)} failed: {detail}")


def run_git_bytes(root: Path, args: list[str], *, max_bytes: int = DEFAULT_MAX_OUTPUT_BYTES) -> bytes:
    data, truncated = run_git_capped(root, args, max_bytes)
    if truncated:
        raise ConfigError(f"git {' '.join(args)} printed more than {max_bytes} bytes")
    assert data is not None
    return data


def run_git(
    root: Path, args: list[str], *, allow_failure: bool = False, max_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
) -> str | None:
    """Run git and return stdout as text; on failure raise, or return None if allowed."""
    data, truncated = run_git_capped(root, args, max_bytes, allow_failure=allow_failure)
    if truncated:
        raise ConfigError(f"git {' '.join(args)} printed more than {max_bytes} bytes")
    if data is None:
        return None
    return data.decode("utf-8", errors="replace")
