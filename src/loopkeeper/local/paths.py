"""Locations and private-file helpers for local review state."""

from __future__ import annotations

import json
import os
import secrets
import stat
from collections.abc import Mapping
from pathlib import Path

from ..errors import ConfigError

STATE_DIR_ENV = "LOOPKEEPER_STATE_DIR"
LOCAL_CONFIG_ENV = "LOOPKEEPER_LOCAL_CONFIG"
TRUST_KEY_ENV = "LOOPKEEPER_TRUST_KEY_FILE"
MAX_JSON_BYTES = 1_000_000


def _home(env: Mapping[str, str]) -> Path:
    home = env.get("HOME")
    return Path(home) if home else Path.home()


def state_dir(env: Mapping[str, str]) -> Path:
    """``$LOOPKEEPER_STATE_DIR``, else ``$XDG_STATE_HOME/loopkeeper``, else ``~/.local/state/loopkeeper``."""
    override = env.get(STATE_DIR_ENV)
    if override:
        return Path(override).expanduser()
    xdg = env.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else _home(env) / ".local" / "state"
    return base / "loopkeeper"


def config_file(env: Mapping[str, str]) -> Path:
    """``$LOOPKEEPER_LOCAL_CONFIG``, else ``~/.config/loopkeeper/local.json``."""
    override = env.get(LOCAL_CONFIG_ENV)
    if override:
        return Path(override).expanduser()
    return _home(env) / ".config" / "loopkeeper" / "local.json"


def default_trust_key_file(env: Mapping[str, str]) -> Path:
    """``$LOOPKEEPER_TRUST_KEY_FILE``, else ``~/.config/loopkeeper/local-trust-keys.json``."""
    override = env.get(TRUST_KEY_ENV)
    if override:
        return Path(override).expanduser()
    return _home(env) / ".config" / "loopkeeper" / "local-trust-keys.json"


def reject_inside_work_tree(path: Path, work_tree: Path, label: str) -> Path:
    """Resolve *path* and refuse it if it is the work tree or inside it.

    The final component must not be a symlink: it is checked before resolving,
    because the later regular-file checks only ever see the resolved target.
    Symlinked parent directories (for example a dotfiles ``~/.config``) are allowed.
    """
    expanded = path.expanduser()
    if expanded.is_symlink():
        raise ConfigError(f"{label} must not be a symlink: {expanded}")
    resolved = expanded.resolve()
    root = work_tree.resolve()
    if resolved == root or root in resolved.parents:
        raise ConfigError(f"{label} must be outside the reviewed work tree: {resolved}")
    return resolved


def ensure_private_dir(path: Path) -> Path:
    """Create *path* and any missing parents with mode 0700. Refuses symlinks.

    Only directories created here are chmodded; an existing directory keeps its
    mode, so pointing an override at ``$HOME`` or a shared folder never changes it.
    """
    if path.is_symlink():
        raise ConfigError(f"refusing symlinked directory: {path}")
    missing: list[Path] = []
    current = path
    while not current.exists() and not current.is_symlink():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            continue
        os.chmod(directory, 0o700)
    if path.is_symlink():
        raise ConfigError(f"refusing symlinked directory: {path}")
    if not path.is_dir():
        raise ConfigError(f"not a directory: {path}")
    return path


def check_regular_file(path: Path, label: str, *, private: bool = False) -> None:
    """Require a regular, non-symlink file; with *private*, no group/other bits."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise ConfigError(f"{label} not found: {path}") from None
    if stat.S_ISLNK(st.st_mode):
        raise ConfigError(f"{label} must not be a symlink: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ConfigError(f"{label} must be a regular file: {path}")
    if private and st.st_mode & 0o077:
        raise ConfigError(f"{label} must not be readable by group or others (chmod 600): {path}")


def atomic_write_text(path: Path, text: str) -> None:
    """Write *text* to *path* (mode 0600) via a temporary sibling and rename."""
    ensure_private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError(f"duplicate key {key!r}")
        result[key] = value
    return result


def load_json_strict(path: Path, label: str) -> object:
    """Parse a JSON file, rejecting symlinks, oversize files and duplicate keys.

    Any failure is reported as ``<label> is corrupt`` with the path, so a broken
    file is never mistaken for an absent one.
    """
    check_regular_file(path, label)
    data = path.read_bytes()
    if len(data) > MAX_JSON_BYTES:
        raise ConfigError(f"{label} is corrupt (larger than {MAX_JSON_BYTES} bytes): {path}")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except ConfigError as exc:
        raise ConfigError(f"{label} is corrupt ({exc}): {path}") from None
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"{label} is corrupt ({exc.__class__.__name__}): {path}") from None


def dump_json(value: object) -> str:
    return json.dumps(value, indent=2, sort_keys=True) + "\n"
