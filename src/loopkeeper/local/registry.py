"""Repository identity and the registry of repositories (spec 5.1 to 5.3)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..errors import ConfigError, TrustError
from .git import run_git
from .locks import METADATA_LOCK_TIMEOUT, metadata_lock, review_lock
from .paths import atomic_write_text, dump_json, load_json_strict, reject_inside_work_tree, state_dir
from .runs import RUN_ID_RE

REGISTRY_SCHEMA = 1
_ENTRY_KEYS = frozenset({"path", "slug", "added_at"})
_REMOTE_SLUG_RE = re.compile(r"[:/]([^/:\s]+/[^/\s]+?)(?:\.git)?$")
_REPO_ID_RE = re.compile(r"^[0-9a-f]{16}$")


@dataclass(frozen=True)
class RepoInfo:
    """``root`` is the work tree being reviewed; ``main_root`` is the main work tree
    of the shared git directory, so every worktree registers the same path and slug."""

    root: Path
    repo_id: str
    slug: str
    main_root: Path | None = None


@dataclass(frozen=True)
class RemoveResult:
    repo_id: str
    unregistered: bool
    purged: bool
    state_path: Path
    run_count: int


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_repo_slug(remote_url: str | None, root: Path) -> str:
    """``owner/name`` from the origin URL, else ``local/<directory name>``."""
    match = _REMOTE_SLUG_RE.search(str(remote_url or "").strip())
    if match:
        return match.group(1)
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", root.name).strip("-") or "repo"
    return f"local/{name}"


def resolve_repo(path: Path) -> RepoInfo:
    """Resolve the work tree containing *path*. Bare repositories are refused."""
    inside = run_git(path, ["rev-parse", "--is-inside-work-tree"], allow_failure=True)
    if (inside or "").strip() != "true":
        raise ConfigError(f"not a git work tree (bare repositories are not supported): {path}")
    root = Path((run_git(path, ["rev-parse", "--show-toplevel"]) or "").strip()).resolve()
    common = (run_git(root, ["rev-parse", "--git-common-dir"]) or "").strip()
    common_path = (root / common).resolve()
    repo_id = hashlib.sha256(str(common_path).encode("utf-8")).hexdigest()[:16]
    main_root = common_path.parent if common_path.name == ".git" else root
    remote = run_git(root, ["remote", "get-url", "origin"], allow_failure=True)
    return RepoInfo(root=root, repo_id=repo_id, slug=parse_repo_slug(remote, main_root), main_root=main_root)


def _registry_path(state: Path) -> Path:
    return state / "registry.json"


def load_registry(state: Path) -> dict[str, dict[str, str]]:
    """Read the registry without a lock (writes are atomic). Corrupt files raise."""
    path = _registry_path(state)
    if not path.exists() and not path.is_symlink():
        return {}
    data = load_json_strict(path, "registry")
    if not isinstance(data, dict) or set(data) != {"schema", "repos"} or data["schema"] != REGISTRY_SCHEMA:
        raise ConfigError(f"registry is corrupt (expected schema {REGISTRY_SCHEMA} with repos): {path}")
    repos = data["repos"]
    if not isinstance(repos, dict):
        raise ConfigError(f"registry is corrupt (repos must be an object): {path}")
    for repo_id, entry in repos.items():
        if (
            not _REPO_ID_RE.match(repo_id)
            or not isinstance(entry, dict)
            or set(entry) != _ENTRY_KEYS
            or not all(isinstance(value, str) for value in entry.values())
        ):
            raise ConfigError(f"registry is corrupt (bad entry {repo_id!r}): {path}")
    return repos


def _save_registry(state: Path, repos: dict[str, dict[str, str]]) -> None:
    atomic_write_text(_registry_path(state), dump_json({"schema": REGISTRY_SCHEMA, "repos": repos}))


def register(state: Path, info: RepoInfo) -> dict[str, str]:
    """Add or refresh *info* in the registry under the metadata lock."""
    with metadata_lock(state):
        repos = load_registry(state)
        existing = repos.get(info.repo_id)
        entry = {
            "path": str(info.main_root or info.root),
            "slug": info.slug,
            "added_at": existing["added_at"] if existing else utc_now(),
        }
        if existing != entry:
            repos[info.repo_id] = entry
            _save_registry(state, repos)
        return entry


def unregister(state: Path, repo_id: str) -> bool:
    """Remove *repo_id* from the registry. Run records are kept."""
    return remove_repo(state, repo_id, purge=False).unregistered


def _repo_state_path(state: Path, repo_id: str) -> Path:
    if not _REPO_ID_RE.fullmatch(repo_id):
        raise ConfigError(f"not a repository ID: {repo_id!r}")
    root = state / "repos"
    if root.is_symlink():
        raise ConfigError(f"repository state root must not be a symlink: {root}")
    if root.exists() and not root.is_dir():
        raise ConfigError(f"repository state root is not a directory: {root}")
    path = root / repo_id
    if path.is_symlink():
        raise ConfigError(f"repository state must not be a symlink: {path}")
    if path.exists() and not path.is_dir():
        raise ConfigError(f"repository state is not a directory: {path}")
    return path


def _purge_tombstone(root: Path, repo_id: str) -> Path:
    for _ in range(100):
        candidate = root / f".{repo_id}.purge.{os.getpid()}.{secrets.token_hex(4)}"
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
    raise ConfigError(f"could not create a purge tombstone under {root}")


def _run_count(path: Path) -> int:
    runs = path / "runs"
    if runs.is_symlink():
        raise ConfigError(f"run state must not be a symlink: {runs}")
    if not runs.exists():
        return 0
    if not runs.is_dir():
        raise ConfigError(f"run state is not a directory: {runs}")
    return sum(1 for child in runs.iterdir() if child.is_dir() and not child.is_symlink() and RUN_ID_RE.fullmatch(child.name))


def remove_repo(
    state: Path,
    repo_id: str,
    *,
    purge: bool,
    before_purge: Callable[[int], None] | None = None,
    lock_timeout: float = METADATA_LOCK_TIMEOUT,
) -> RemoveResult:
    """Unregister a repository, optionally deleting its private state.

    Purge is a two-phase operation: rename the validated repository directory
    to a private tombstone, persist the registry change, then remove the
    tombstone. A registry write failure restores the original directory.
    """
    path = _repo_state_path(state, repo_id)
    review_guard = review_lock(state, repo_id, lock_timeout) if purge else nullcontext()
    with review_guard:
        with metadata_lock(state):
            repos = load_registry(state)
            if repo_id not in repos:
                return RemoveResult(repo_id, False, False, path, 0)
            original_entry = repos[repo_id]
            tombstone: Path | None = None
            run_count = _run_count(path) if purge and path.exists() else 0
            if purge and before_purge is not None:
                before_purge(run_count)
            if purge and path.exists():
                root = path.parent
                tombstone = _purge_tombstone(root, repo_id)
                os.replace(path, tombstone)
            del repos[repo_id]
            try:
                _save_registry(state, repos)
            except BaseException:
                if tombstone is not None:
                    os.replace(tombstone, path)
                raise
            if tombstone is not None:
                try:
                    shutil.rmtree(tombstone)
                except BaseException:
                    # Do not leave the registry unregistered while state remains
                    # under a hidden tombstone. Restore both sides and surface
                    # the cleanup failure to the caller.
                    repos[repo_id] = original_entry
                    try:
                        _save_registry(state, repos)
                    finally:
                        if tombstone.exists() and not path.exists():
                            os.replace(tombstone, path)
                    raise
            return RemoveResult(repo_id, True, purge, path, run_count)


def add_repos_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="repos_command", required=True)
    list_p = sub.add_parser("list", help="list registered repositories")
    list_p.add_argument("--json", action="store_true", help="print JSON")
    add_p = sub.add_parser("add", help="register a repository")
    add_p.add_argument("--repo", default=None, help="path inside the repository (default: current directory)")
    remove_p = sub.add_parser("remove", help="unregister a repository; optionally purge its local state")
    remove_p.add_argument("repo_id", help="repository ID from `loopkeeper repos list`")
    remove_p.add_argument("--purge", action="store_true", help="delete this repository's local state")
    remove_p.add_argument("--yes", action="store_true", help="confirm the destructive --purge operation")


def cmd_repos(args: argparse.Namespace) -> int:
    """Entry point from ``loopkeeper.cli``. Prints a one-line reason before re-raising."""
    try:
        return _repos(args)
    except (ConfigError, TrustError, PermissionError) as exc:
        print(f"repos: {exc}", file=sys.stderr)
        raise


def _repos(args: argparse.Namespace) -> int:
    state = state_dir(os.environ)
    if args.repos_command == "list":
        repos = load_registry(state)
        if args.json:
            print(json.dumps(repos, indent=2, sort_keys=True))
        else:
            for repo_id, entry in sorted(repos.items(), key=lambda item: item[1]["slug"]):
                print(f"{repo_id}  {entry['slug']}  {entry['path']}")
        return 0
    if args.repos_command == "add":
        info = resolve_repo(Path(args.repo) if args.repo else Path.cwd())
        reject_inside_work_tree(state, info.root, "state directory")
        register(state, info)
        print(f"{info.repo_id}  {info.slug}  {info.main_root or info.root}")
        return 0
    if not _REPO_ID_RE.match(args.repo_id):
        raise ConfigError(f"not a repository ID: {args.repo_id!r}")
    purge = bool(getattr(args, "purge", False))
    confirmed = bool(getattr(args, "yes", False))
    if purge and not confirmed:
        raise ConfigError("--purge requires --yes")
    if confirmed and not purge:
        raise ConfigError("--yes is only valid with --purge")
    result = remove_repo(
        state,
        args.repo_id,
        purge=purge,
        before_purge=(lambda count: print(f"purging {args.repo_id}: {count} run(s)", flush=True)) if purge else None,
    )
    if not result.unregistered:
        raise ConfigError(f"repository {args.repo_id} is not registered")
    if result.purged:
        print(f"removed {args.repo_id}; purged {result.run_count} run(s) and local state")
    else:
        print(f"removed {args.repo_id}; run records kept under {state / 'repos' / args.repo_id}")
    return 0
