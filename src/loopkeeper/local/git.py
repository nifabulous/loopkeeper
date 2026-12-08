"""Bounded git subprocess helpers for local review.

Every call reads git's stdout through a byte ceiling and kills git once the
ceiling is passed, so a huge diff or file listing is never held in memory in
full. stderr goes to a temporary file and only its start is read.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Callable, Mapping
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
    "GIT_REPLACE_REF_BASE",
)
# Replacement objects (`git replace`) and grafts would make git show different
# content from the commits actually pushed, so every call disables both. The graft
# file points below /dev/null: git skips a path it cannot open without a word,
# whereas an openable empty file makes it print a deprecation hint on every call,
# which would crowd the real error out of the bounded stderr detail.
_CONTENT_ENV = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": os.path.join(os.devnull, "none")}


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    for name in _LOCATION_ENV:
        env.pop(name, None)
    env.update(_CONTENT_ENV)
    return env


def _stream(
    root: Path, args: list[str], consume: Callable[[bytes], bool], env: Mapping[str, str] | None = None
) -> tuple[int, bool, str]:
    """Run git, passing stdout chunks to *consume* until it returns False.

    Returns ``(returncode, stopped_early, stderr_start)``. When *consume* stops
    the read, git is killed and its return code is not meaningful.
    """
    if not root.is_dir():
        raise ConfigError(f"not a directory: {root}")
    with tempfile.TemporaryFile() as stderr_file:
        proc = subprocess.Popen(
            ["git", *args],
            cwd=root,
            env=dict(env) if env is not None else _git_env(),
            stdout=subprocess.PIPE,
            stderr=stderr_file,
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


def hook_git_env(env: Mapping[str, str]) -> dict[str, str]:
    """*env* with git's location variables kept (a hook's ``GIT_DIR``) and content overrides applied."""
    return {**env, **_CONTENT_ENV}


def run_git_capped(
    root: Path,
    args: list[str],
    max_bytes: int,
    *,
    allow_failure: bool = False,
    env: Mapping[str, str] | None = None,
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

    returncode, truncated, detail = _stream(root, args, consume, env)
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
    root: Path,
    args: list[str],
    *,
    allow_failure: bool = False,
    max_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Run git and return stdout as text; on failure raise, or return None if allowed.

    *env* replaces the default environment (``_git_env()``); only the pre-push
    hook passes one, from ``hook_git_env``, to address the repository git named.
    """
    data, truncated = run_git_capped(root, args, max_bytes, allow_failure=allow_failure, env=env)
    if truncated:
        raise ConfigError(f"git {' '.join(args)} printed more than {max_bytes} bytes")
    if data is None:
        return None
    return data.decode("utf-8", errors="replace")


def _git_text(cwd: Path, args: list[str], env: Mapping[str, str]) -> str | None:
    out = bytearray()

    def collect(chunk: bytes) -> bool:
        out.extend(chunk)
        return len(out) <= DEFAULT_MAX_OUTPUT_BYTES

    returncode, truncated, _ = _stream(cwd, args, collect, env)
    if returncode != 0 or truncated:
        return None
    return out.decode("utf-8", errors="replace").strip()


def _maps_to(root: Path, git_dir: Path) -> bool:
    if not root.is_dir():
        return False
    mapped = _git_text(root, ["rev-parse", "--absolute-git-dir"], _git_env())
    return bool(mapped) and Path(mapped).resolve() == git_dir


def locate_hook_repo(cwd: Path, env: Mapping[str, str]) -> tuple[bool, Path | None]:
    """Where a hook's repository is: ``(is_bare, work_tree_root)``.

    git may set ``GIT_DIR`` (and ``GIT_WORK_TREE``) for a hook, for example for
    ``git --git-dir=... push`` or in a linked worktree; they name the repository
    being pushed even when ``cwd`` belongs to another one. The work tree is the
    first of ``GIT_WORK_TREE``, the work tree around ``cwd``, or the one the git
    directory's own layout points to, that maps back to that git directory.
    Anything else refuses the push.
    """
    hook_env = hook_git_env(env)
    if _git_text(cwd, ["rev-parse", "--is-bare-repository"], hook_env) == "true":
        return True, None
    git_dir_text = _git_text(cwd, ["rev-parse", "--absolute-git-dir"], hook_env)
    if not git_dir_text:
        raise ConfigError(f"could not find the repository being pushed from {cwd}")
    git_dir = Path(git_dir_text).resolve()
    candidates: list[Path] = []
    if env.get("GIT_WORK_TREE"):
        candidates.append((cwd / env["GIT_WORK_TREE"]).resolve())
    else:
        toplevel = _git_text(cwd, ["rev-parse", "--show-toplevel"], _git_env())
        if toplevel:
            candidates.append(Path(toplevel).resolve())
        if (git_dir / "commondir").is_file() and (git_dir / "gitdir").is_file():
            # git 2.48+ may record a relative path (--relative-paths), relative to this directory.
            dot_git = Path((git_dir / "gitdir").read_text(encoding="utf-8").strip())
            candidates.append((git_dir / dot_git).resolve().parent)
        elif git_dir.name == ".git":
            candidates.append(git_dir.parent)
    for root in candidates:
        if _maps_to(root, git_dir):
            return False, root
    raise ConfigError(
        f"cannot find a work tree for {git_dir} whose .git points back to it; Loopkeeper reviews need one "
        "(a repository whose work tree has no .git, such as a dotfiles setup, cannot be gated)"
    )
