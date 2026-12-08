"""``loopkeeper hooks``: install the pre-push shim and run the pre-push gate (spec section 7).

Ported from player-stat-app ``scripts/install-git-hooks.js`` and
``scripts/pre-push-loopkeeper.sh``.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import stat
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from ..artifacts import read_resource_text
from ..errors import ConfigError
from .git import run_git

MANAGED_MARKER = "# loopkeeper-managed-pre-push"
SHIM_RESOURCE = "local/pre-push.sh"
MAX_EXISTING_HOOK_BYTES = 1_000_000


# --------------------------------------------------------------------------
# hooks install (spec 7.10 to 7.15)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class InstallResult:
    installed: bool
    target: str | None = None
    preserved: bool = False
    reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _is_disabled_sentinel(value: str) -> bool:
    text = value.strip()
    return text == "/dev/null" or text.upper() == "NUL"


def _hooks_path_config(root: Path, scope: Sequence[str]) -> str:
    value = run_git(root, ["config", *scope, "--get", "core.hooksPath"], allow_failure=True)
    return (value or "").strip()


def resolve_hooks_dir(root: Path, *, allow_global: bool) -> tuple[Path | None, str | None]:
    """The directory git runs hooks from, or ``(None, reason)`` when installing there is refused.

    A local ``core.hooksPath`` wins; one set only globally or system-wide is used
    only with *allow_global*. ``/dev/null`` and ``NUL`` mean hooks are disabled.
    """
    local = _hooks_path_config(root, ["--local"])
    effective = _hooks_path_config(root, [])
    if effective and _is_disabled_sentinel(effective):
        return None, f"git hooks are disabled (core.hooksPath={effective})"
    if effective and not local and not allow_global:
        return None, (
            "core.hooksPath is set globally or system-wide; not installing there "
            "(pass --allow-global-hooks to opt in)"
        )
    configured = local or effective
    if configured:
        expanded = _hooks_path_config(root, ["--local", "--path"] if local else ["--path"]) or configured
        if _is_disabled_sentinel(expanded):
            return None, f"git hooks are disabled (core.hooksPath={expanded})"
        hooks_dir = Path(expanded)
    else:
        hooks_dir = Path((run_git(root, ["rev-parse", "--git-path", "hooks"]) or "").strip())
    if not hooks_dir.is_absolute():
        hooks_dir = root / hooks_dir
    return hooks_dir, None


def is_managed_hook(text: str) -> bool:
    """A hook Loopkeeper wrote: a shebang line, then exactly the marker line.

    A custom hook that only mentions the marker somewhere is not managed and is
    never replaced without ``--force``.
    """
    lines = text.splitlines()
    return len(lines) >= 2 and lines[0].startswith("#!") and lines[1].strip() == MANAGED_MARKER


def _read_existing_hook(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        data = os.read(fd, MAX_EXISTING_HOOK_BYTES)
    finally:
        os.close(fd)
    return data.decode("utf-8", errors="replace")


def _write_executable(target: Path, text: str) -> None:
    """Write *text* to *target* with mode 0755 through a temporary sibling and rename."""
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o755)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fchmod(handle.fileno(), 0o755)
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


def install_pre_push(root: Path, *, force: bool = False, allow_global: bool = False) -> InstallResult:
    """Install the managed ``pre-push`` shim into the repository's active hooks directory."""
    inside = run_git(root, ["rev-parse", "--is-inside-work-tree"], allow_failure=True)
    if (inside or "").strip() != "true":
        return InstallResult(installed=False, reason="not a git work tree")
    top = Path((run_git(root, ["rev-parse", "--show-toplevel"]) or "").strip()).resolve()
    hooks_dir, reason = resolve_hooks_dir(top, allow_global=allow_global)
    if hooks_dir is None:
        return InstallResult(installed=False, reason=reason)
    if hooks_dir.exists() and not hooks_dir.is_dir():
        return InstallResult(installed=False, reason=f"git hooks path is not a directory ({hooks_dir})")
    hooks_dir.mkdir(parents=True, exist_ok=True)
    target = hooks_dir / "pre-push"
    if target.is_symlink():
        return InstallResult(
            installed=False,
            target=str(target),
            preserved=True,
            reason="existing pre-push is a symlink; it is never followed or replaced (remove it, then install again)",
        )
    if target.exists():
        if not stat.S_ISREG(os.lstat(target).st_mode):
            return InstallResult(
                installed=False, target=str(target), preserved=True, reason="existing pre-push is not a regular file"
            )
        if not force and not is_managed_hook(_read_existing_hook(target)):
            return InstallResult(
                installed=False,
                target=str(target),
                preserved=True,
                reason="existing custom pre-push hook preserved (pass --force to replace it)",
            )
    _write_executable(target, read_resource_text(SHIM_RESOURCE))
    return InstallResult(installed=True, target=str(target))


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def add_hooks_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="hooks_command", required=True)
    install = sub.add_parser("install", help="install the managed pre-push hook")
    install.add_argument("--repo", default=None, help="path inside the repository (default: current directory)")
    install.add_argument("--force", action="store_true", help="replace an existing custom pre-push hook")
    install.add_argument(
        "--allow-global-hooks",
        dest="allow_global_hooks",
        action="store_true",
        help="install into a core.hooksPath set globally or system-wide",
    )
    install.add_argument("--json", action="store_true", help="print the result as JSON")

def cmd_hooks(args: argparse.Namespace) -> int:
    """Entry point from ``loopkeeper.cli``."""
    if args.hooks_command == "install":
        try:
            result = install_pre_push(
                Path(args.repo) if args.repo else Path.cwd(), force=args.force, allow_global=args.allow_global_hooks
            )
        except (ConfigError, OSError) as exc:
            result = InstallResult(installed=False, reason=str(exc))
        if args.json:
            print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
        elif result.installed:
            print(f"installed pre-push hook: {result.target}")
        else:
            print(f"hooks install: not installed: {result.reason}", file=sys.stderr)
        return 0 if result.installed else 2
    raise AssertionError(f"unknown hooks command {args.hooks_command!r}")
