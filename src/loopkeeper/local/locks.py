"""Review and metadata locks (spec 5.6 to 5.6c).

The review lock serializes reviews of one repository and is held across the
model call. The metadata lock guards ``registry.json`` and dispositions for one
read-modify-write at a time and is never held across a model call. Order is
fixed: review lock, then metadata lock, never the reverse. Readers of run
records take no lock.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..errors import ConfigError
from .paths import ensure_private_dir

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

METADATA_LOCK_TIMEOUT = 10.0
_POLL_SECONDS = 0.05


def require_posix_locking() -> None:
    if fcntl is None:
        raise ConfigError("local review needs POSIX file locking (macOS or Linux); this platform is not supported")


def _read_holder(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text if text.isdigit() else None


@contextmanager
def file_lock(path: Path, timeout: float, label: str) -> Iterator[None]:
    """Hold an exclusive ``flock`` on *path*, waiting up to *timeout* seconds."""
    require_posix_locking()
    ensure_private_dir(path.parent)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + max(timeout, 0.0)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    holder = _read_holder(path)
                    held_by = f" (held by PID {holder})" if holder else ""
                    raise ConfigError(f"{label} is busy{held_by}; gave up after {timeout:g}s: {path}") from None
                time.sleep(_POLL_SECONDS)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def review_lock(state: Path, repo_id: str, timeout: float):
    return file_lock(state / "repos" / repo_id / "review.lock", timeout, "review lock")


def metadata_lock(state: Path, timeout: float = METADATA_LOCK_TIMEOUT):
    return file_lock(state / "meta.lock", timeout, "metadata lock")
