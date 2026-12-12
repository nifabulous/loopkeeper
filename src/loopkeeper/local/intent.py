"""Optional, bounded change intent supplied as untrusted review input."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from ..errors import ConfigError, SecurityError

MAX_INTENT_BYTES = 8_192
_HEX_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ChangeIntent:
    text: str
    source: str
    sha256: str


def load_change_intent(root: Path, explicit: Path | None) -> ChangeIntent | None:
    """Load one explicit intent file confined to *root*.

    Intent is advisory data. It is bounded, hashed from raw UTF-8 bytes for
    cache identity, and never read from an implicit repository path.
    """
    if explicit is None:
        return None
    if not isinstance(explicit, Path):
        raise TypeError("intent path must be Path or None")
    candidate = explicit if explicit.is_absolute() else root / explicit
    if candidate.is_symlink():
        raise SecurityError(f"change intent must not be a symlink: {candidate}")
    try:
        resolved_root = root.resolve()
        resolved = candidate.resolve()
        resolved.relative_to(resolved_root)
    except ValueError:
        raise SecurityError(f"change intent must be inside the reviewed work tree: {candidate}") from None
    except OSError as exc:
        raise SecurityError(f"cannot resolve change intent: {exc}") from exc
    try:
        mode = os.lstat(resolved).st_mode
    except FileNotFoundError:
        raise ConfigError(f"change intent not found: {resolved}") from None
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        raise SecurityError(f"change intent must be a regular file: {resolved}")
    with resolved.open("rb") as handle:
        raw = handle.read(MAX_INTENT_BYTES + 1)
    if len(raw) > MAX_INTENT_BYTES:
        raise ConfigError(f"change intent is larger than {MAX_INTENT_BYTES:,} bytes: {resolved}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(f"change intent is not UTF-8: {resolved}") from None
    source = resolved.relative_to(resolved_root).as_posix()
    return ChangeIntent(text=text, source=source, sha256=hashlib.sha256(raw).hexdigest())
