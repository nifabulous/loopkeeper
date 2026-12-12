"""Shared review-base selection for hand-run reviews and the push gate."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..errors import ConfigError
from .git import run_git

BASE_BRANCHES = ("main", "master")


@dataclass(frozen=True)
class ExpectedBase:
    ref: str
    merge_base: str


def resolve_commit(root: Path, rev: str, env: Mapping[str, str] | None = None) -> str | None:
    sha = run_git(root, ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"], allow_failure=True, env=env)
    return sha.strip() if sha and sha.strip() else None


def configured_remote(root: Path, name: str | None, env: Mapping[str, str] | None = None) -> str | None:
    """Return a configured remote name whose tracking ref grammar is valid."""
    if not name or name.startswith("-"):
        return None
    if not run_git(root, ["config", "--get", f"remote.{name}.url"], allow_failure=True, env=env):
        return None
    valid = run_git(root, ["check-ref-format", f"refs/remotes/{name}/main"], allow_failure=True, env=env)
    return name if valid is not None else None


def base_candidates(root: Path, remote: str | None, env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Return full refs that may be the review base for *remote*.

    The pushed remote is considered first, then the canonical ``upstream``
    remote, then local main/master. A remote URL or unconfigured name has no
    trustworthy tracking state and therefore contributes no candidates.
    """
    pushed = configured_remote(root, "origin" if remote is None else remote, env)
    if remote is not None and pushed is None:
        return ()
    remotes = [pushed] if pushed else []
    upstream = configured_remote(root, "upstream", env)
    if upstream and upstream not in remotes:
        remotes.append(upstream)
    names = [f"refs/remotes/{name}/{branch}" for name in remotes for branch in BASE_BRANCHES]
    names += [f"refs/heads/{branch}" for branch in BASE_BRANCHES]
    return tuple(names)


def expected_base(
    root: Path,
    sha: str,
    candidates: Sequence[str],
    env: Mapping[str, str] | None = None,
    *,
    allow_same_head: bool = False,
) -> ExpectedBase | None:
    """Select the candidate leaving the fewest commits from its merge base."""
    best: tuple[int, int, ExpectedBase] | None = None
    for index, candidate in enumerate(candidates):
        is_local = not candidate.startswith("refs/remotes/")
        if is_local and best is not None:
            break
        candidate_sha = resolve_commit(root, candidate, env)
        if candidate_sha is None:
            continue
        merge_base = (run_git(root, ["merge-base", candidate_sha, sha], allow_failure=True, env=env) or "").strip()
        if not merge_base or (merge_base == sha and not allow_same_head):
            continue
        if is_local:
            return ExpectedBase(ref=candidate, merge_base=merge_base)
        count = int(
            (run_git(root, ["rev-list", "--count", f"{merge_base}..{sha}"], env=env) or "0").strip() or 0
        )
        if best is None or count < best[0]:
            best = (count, index, ExpectedBase(ref=candidate, merge_base=merge_base))
    return best[2] if best else None


def select_base(
    root: Path,
    head_sha: str,
    *,
    requested: str | None = None,
    remote: str | None = None,
    env: Mapping[str, str] | None = None,
    allow_same_head: bool = False,
) -> ExpectedBase:
    """Select one base using the same rules for CLI and hook callers."""
    if requested is not None:
        candidate_sha = resolve_commit(root, requested, env)
        if candidate_sha is None:
            raise ConfigError(f'base ref "{requested}" not found')
        merge_base = (run_git(root, ["merge-base", candidate_sha, head_sha], allow_failure=True, env=env) or "").strip()
        if not merge_base:
            raise ConfigError(f'no merge base between "{requested}" and {head_sha[:12]}')
        return ExpectedBase(ref=requested, merge_base=merge_base)
    selected = expected_base(
        root,
        head_sha,
        base_candidates(root, remote, env),
        env,
        allow_same_head=allow_same_head,
    )
    if selected is None:
        candidates = base_candidates(root, remote, env)
        raise ConfigError(
            f"could not resolve a base revision (tried {', '.join(candidates)}); "
            "pass --base with the branch you merge into"
        )
    return selected
