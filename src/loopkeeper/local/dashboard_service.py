"""Application services shared by the CLI and localhost dashboard."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..errors import ConfigError
from .assurance import build_assurance_summary
from .dispositions import mark_finding_disposition, select_finding
from .git import run_git, run_git_capped
from .history import build_local_history
from .locks import METADATA_LOCK_TIMEOUT, review_lock
from .registry import load_registry, load_registry_page, resolve_repo
from .review import check_branch_label
from .runs import RUN_ID_RE, read_run_record, runs_root
from .setup import SetupPlan, apply_init, collect_status, plan_init
from .paths import reject_inside_work_tree, state_dir

MAX_WORKSPACE_REPOS = 128
MAX_BRANCHES = 256
MAX_BRANCH_LIST_BYTES = 256 * 1024
MAX_CHANGE_RUNS = 128
MAX_CHANGE_RUN_BYTES = 512 * 1024


@dataclass(frozen=True)
class RepoView:
    repo_id: str
    slug: str
    path: str
    protection: str
    protection_reason: str
    base_ref: str | None
    head_sha: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "repo_id": self.repo_id,
            "slug": self.slug,
            "path": self.path,
            "protection": self.protection,
            "protection_reason": self.protection_reason,
            "base_ref": self.base_ref,
            "head_sha": self.head_sha,
        }


@dataclass(frozen=True)
class WorkspaceView:
    repos: tuple[RepoView, ...]
    truncated: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "repos": [repo.to_dict() for repo in self.repos],
            "truncated": self.truncated,
            "repo_limit": MAX_WORKSPACE_REPOS,
        }


@dataclass(frozen=True)
class ChangeView:
    repo: RepoView
    branch: str
    assurance: dict[str, object]
    runs: tuple[dict[str, object], ...]
    runs_truncated: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.repo.to_dict(),
            "branch": self.branch,
            "assurance": self.assurance,
            "runs": list(self.runs),
            "runs_truncated": self.runs_truncated,
            "run_limit": MAX_CHANGE_RUNS,
        }


@dataclass(frozen=True)
class BranchView:
    branch: str
    head_sha: str
    run_count: int
    freshness: str
    gate: dict[str, object]
    arbiter: dict[str, object] | None
    segment: dict[str, object] | None
    head_reviewed: bool
    no_decision_reason: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "branch": self.branch,
            "head_sha": self.head_sha,
            "run_count": self.run_count,
            "freshness": self.freshness,
            "gate": self.gate,
            "arbiter": self.arbiter,
            "segment": self.segment,
            "head_reviewed": self.head_reviewed,
            "no_decision_reason": self.no_decision_reason,
        }


_BRANCH_RECORD_RE = re.compile(r"^(?P<branch>[^\x00]+)\x00(?P<head>[0-9a-f]+)$")


def _env_for_state(state: Path, env: Mapping[str, str] | None = None) -> dict[str, str]:
    return {**(os.environ if env is None else env), "LOOPKEEPER_STATE_DIR": str(state)}


def _repo_view(
    state: Path, repo_id: str, entry: dict[str, str], *, env: Mapping[str, str] | None = None
) -> RepoView:
    root = Path(entry["path"])
    info = resolve_repo(root)
    reject_inside_work_tree(state, info.root, "state directory")
    status = collect_status(info, _env_for_state(state, env))
    return RepoView(
        repo_id=repo_id,
        slug=entry["slug"],
        path=str(info.root),
        protection=status.protection,
        protection_reason=status.protection_reason,
        base_ref=status.base_ref,
        head_sha=status.head_sha,
    )


def workspace_view(state: Path, *, env: Mapping[str, str] | None = None) -> WorkspaceView:
    repos, truncated = load_registry_page(state, MAX_WORKSPACE_REPOS)
    views: list[RepoView] = []
    for repo_id, entry in sorted(repos.items(), key=lambda item: item[1]["slug"]):
        views.append(_repo_view(state, repo_id, entry, env=env))
    return WorkspaceView(tuple(views), truncated=truncated)


def _registered_entry(state: Path, repo_id: str) -> dict[str, str]:
    repos = load_registry(state)
    entry = repos.get(repo_id)
    if entry is None:
        raise ConfigError(f"repository {repo_id} is not registered")
    info = resolve_repo(Path(entry["path"]))
    reject_inside_work_tree(state, info.root, "state directory")
    return entry


def change_view(
    state: Path, repo_id: str, branch: str, *, env: Mapping[str, str] | None = None
) -> ChangeView:
    entry = _registered_entry(state, repo_id)
    local_env = _env_for_state(state, env)
    repo = _repo_view(state, repo_id, entry, env=local_env)
    root = Path(entry["path"])
    check_branch_label(root, branch)
    entries, history_truncated = _bounded_run_entries(state, repo_id, MAX_CHANGE_RUNS)
    all_runs = [record for _path, record in entries if record.get("branch") == branch]
    if history_truncated:
        assurance = {
            "status": "unavailable",
            "reason": f"review history exceeds the dashboard limit of {MAX_CHANGE_RUNS} runs",
        }
    else:
        assurance = build_assurance_summary(
            root,
            state,
            branch=branch,
            env=local_env,
            entries=entries,
        ).to_dict()
    runs: list[dict[str, object]] = []
    run_bytes = 0
    runs_truncated = False
    for record in all_runs:
        if len(runs) >= MAX_CHANGE_RUNS:
            runs_truncated = True
            break
        encoded_size = len(json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        if run_bytes + encoded_size > MAX_CHANGE_RUN_BYTES:
            runs_truncated = True
            break
        runs.append(record)
        run_bytes += encoded_size
    if len(runs) < len(all_runs) or history_truncated:
        runs_truncated = True
    return ChangeView(
        repo=repo,
        branch=branch,
        assurance=assurance,
        runs=tuple(runs),
        runs_truncated=runs_truncated,
    )


def arbitrate_action(
    state: Path, repo_id: str, branch: str, *, env: Mapping[str, str] | None = None
) -> dict[str, object]:
    """Expose the existing deterministic arbiter as a dashboard action."""
    change = change_view(state, repo_id, branch, env=env)
    assurance = change.assurance
    decision = assurance.get("arbiter")
    if not isinstance(decision, dict):
        reason = assurance.get("reason") if assurance.get("status") == "unavailable" else "no valid local history"
        return {
            "repo": change.repo.to_dict(),
            "branch": branch,
            "head_sha": assurance.get("head_sha"),
            "decision": None,
            "reason": str(reason),
        }
    return {
        "repo": change.repo.to_dict(),
        "branch": branch,
        "head_sha": assurance.get("head_sha"),
        "decision": decision,
        "reason": "",
    }


def review_action(
    state: Path, repo_id: str, branch: str, *, env: Mapping[str, str] | None = None
) -> dict[str, object]:
    """Run a fresh committed local review for a registered branch."""
    entry = _registered_entry(state, repo_id)
    root = Path(entry["path"])
    check_branch_label(root, branch)
    head_sha = (run_git(root, ["rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}"], allow_failure=True) or "").strip()
    if not head_sha:
        raise ConfigError(f"branch {branch!r} was not found")
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO
    from types import SimpleNamespace

    from .review import DEFAULT_MAX_DIFF_BYTES, DEFAULT_LOCK_TIMEOUT, _review

    args = SimpleNamespace(
        repo=str(root),
        remote=None,
        base=None,
        # Review the immutable commit we resolved above, not the mutable
        # branch ref. The branch may advance while the model is running.
        head=head_sha,
        session=None,
        intent=None,
        mode="committed",
        model=None,
        api_base_url=None,
        api_style=None,
        api_key_file=None,
        max_output_tokens=None,
        max_output_bytes=None,
        request_timeout=None,
        reasoning_effort=None,
        max_diff_bytes=DEFAULT_MAX_DIFF_BYTES,
        gate=None,
        trigger="dashboard",
        branch_label=branch,
        lock_timeout=DEFAULT_LOCK_TIMEOUT,
        trust_key_file=None,
        dry_run=False,
        json=False,
    )
    local_env = _env_for_state(state, env)
    # The CLI review path prints the model artifact for terminal users. A
    # dashboard job persists the structured run instead, so keep that output
    # out of the server process while preserving the same review authority.
    captured = StringIO()
    with redirect_stdout(captured), redirect_stderr(StringIO()):
        exit_code = _review(args, local_env, [])
    recorded = re.search(rf"^Run (?P<run_id>{RUN_ID_RE.pattern[1:-1]}) recorded", captured.getvalue(), re.MULTILINE)
    if recorded is None:
        raise ConfigError("dashboard review completed without a run record")
    run_id = recorded.group("run_id")
    record = read_run_record(runs_root(state, repo_id) / run_id / "run.json")
    return {
        "kind": "review",
        "repo_id": repo_id,
        "repo": entry["slug"],
        "branch": branch,
        "head_sha": head_sha,
        "exit_code": exit_code,
        "run": record,
    }


def _local_branches(root: Path) -> dict[str, str]:
    raw, truncated = run_git_capped(
        root,
        ["for-each-ref", "--format=%(refname:short)%00%(objectname)", "refs/heads"],
        MAX_BRANCH_LIST_BYTES,
    )
    if truncated:
        raise ConfigError(f"branch listing exceeds the dashboard limit of {MAX_BRANCH_LIST_BYTES} bytes")
    assert raw is not None
    output = raw.decode("utf-8", errors="replace")
    branches: dict[str, str] = {}
    for line in (output or "").splitlines():
        if len(branches) >= MAX_BRANCHES:
            raise ConfigError(f"branch listing exceeds the dashboard limit of {MAX_BRANCHES} branches")
        match = _BRANCH_RECORD_RE.fullmatch(line)
        if match is None:
            raise ConfigError("git returned an invalid local branch listing")
        branches[match.group("branch")] = match.group("head")
    return branches


def _run_directories(state: Path, repo_id: str, limit: int) -> tuple[list[Path], bool]:
    root = runs_root(state, repo_id)
    if not root.is_dir() or root.is_symlink():
        return [], False
    candidates: list[Path] = []
    with os.scandir(root) as iterator:
        while len(candidates) < limit + 1:
            try:
                item = next(iterator)
            except StopIteration:
                break
            if item.is_symlink() or not item.is_dir(follow_symlinks=False) or RUN_ID_RE.fullmatch(item.name) is None:
                continue
            candidates.append(Path(item.path))
    return candidates, len(candidates) > limit


def _bounded_run_entries(
    state: Path, repo_id: str, limit: int
) -> tuple[list[tuple[Path, dict[str, object]]], bool]:
    candidates, truncated = _run_directories(state, repo_id, limit)
    candidates.sort(key=lambda path: path.name)
    entries: list[tuple[Path, dict[str, object]]] = []
    for run_dir in candidates[:limit]:
        record_path = run_dir / "run.json"
        if not record_path.exists() and not record_path.is_symlink():
            continue
        entries.append((run_dir, read_run_record(record_path)))
    return entries, truncated


def branch_views(state: Path, repo_id: str, *, env: Mapping[str, str] | None = None) -> tuple[BranchView, ...]:
    """Return local branches with the same assurance and arbitration evidence as a change view."""
    entry = _registered_entry(state, repo_id)
    root = Path(entry["path"])
    local_env = _env_for_state(state, env)
    branches = _local_branches(root)
    entries, history_truncated = _bounded_run_entries(state, repo_id, MAX_CHANGE_RUNS)
    if history_truncated:
        raise ConfigError(f"branch views unavailable: review history exceeds the dashboard limit of {MAX_CHANGE_RUNS} runs")

    views: list[BranchView] = []
    for branch, head_sha in sorted(branches.items()):
        assurance = build_assurance_summary(
            root,
            state,
            branch=branch,
            env=local_env,
            entries=entries,
        ).to_dict()
        local = build_local_history(
            root,
            state,
            repo_id,
            entry["slug"],
            branch=branch,
            selected_head=head_sha,
            entries=entries,
        )
        runs = sum(1 for _path, record in entries if record.get("mode") == "committed" and record.get("branch") == branch)
        views.append(
            BranchView(
                branch=branch,
                head_sha=head_sha,
                run_count=runs,
                freshness=str(assurance["freshness"]),
                gate=dict(assurance["gate"]),
                arbiter=dict(assurance["arbiter"]) if isinstance(assurance.get("arbiter"), dict) else None,
                segment=local.segment.to_dict(),
                head_reviewed=local.head_reviewed,
                no_decision_reason=local.no_decision_reason,
            )
        )
    return tuple(views)


def setup_view(
    state: Path, repo_id: str, *, env: Mapping[str, str] | None = None, hook: bool = True
) -> dict[str, object]:
    entry = _registered_entry(state, repo_id)
    local_env = _env_for_state(state, env)
    info = resolve_repo(Path(entry["path"]))
    status = collect_status(info, local_env)
    plan = setup_preview(info.root, local_env, hook=hook)
    return {
        "status": status.to_dict(),
        "plan": plan.to_dict(),
        "plan_digest": plan_digest(plan),
    }


def run_view(state: Path, repo_id: str, run_id: str) -> dict[str, object]:
    if RUN_ID_RE.fullmatch(run_id) is None:
        raise ConfigError("run not found")
    _registered_entry(state, repo_id)
    run_dir = runs_root(state, repo_id) / run_id
    record_path = run_dir / "run.json"
    if run_dir.is_symlink() or not run_dir.is_dir() or not record_path.exists():
        raise ConfigError("run not found")
    record = read_run_record(record_path)
    if record.get("run_id") != run_id or record.get("repo_id") != repo_id:
        raise ConfigError("run record belongs to another repository")
    return record


def finding_view(
    state: Path, repo_id: str, branch: str, finding_id: str, *, env: Mapping[str, str] | None = None
) -> dict[str, object]:
    change = change_view(state, repo_id, branch, env=env)
    findings = change.assurance.get("findings")
    if not isinstance(findings, list):
        raise ConfigError("finding not found")
    finding = next((item for item in findings if isinstance(item, dict) and item.get("id") == finding_id), None)
    if finding is None:
        raise ConfigError("finding not found")
    dispositions = change.assurance.get("dispositions")
    disposition = None
    if isinstance(dispositions, list):
        disposition = next(
            (item for item in dispositions if isinstance(item, dict) and item.get("id") == finding_id), None
        )
    return {"repo": change.repo.to_dict(), "branch": branch, "finding": finding, "disposition": disposition}


def disposition_action(
    state: Path,
    repo_id: str,
    branch: str,
    finding_id: str,
    disposition: str,
    note: str,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Annotate the finding currently shown by the dashboard.

    The source run is selected from the same bounded history used by the
    change view.  The disposition writer remains the CLI's authority and the
    returned view is recomputed so annotations cannot affect gate/arbitration.
    """
    detail = finding_view(state, repo_id, branch, finding_id, env=env)
    finding = detail["finding"]
    if not isinstance(finding, dict):  # pragma: no cover - finding_view enforces this
        raise ConfigError("finding not found")
    file = finding.get("file")
    category = finding.get("cat")
    if not isinstance(file, str) or not isinstance(category, str):
        raise ConfigError("finding not found")
    entries, _truncated = _bounded_run_entries(state, repo_id, MAX_CHANGE_RUNS)
    for _run_dir, record in reversed(entries):
        if record.get("branch") != branch or not isinstance(record.get("run_id"), str):
            continue
        try:
            select_finding(state, repo_id, record["run_id"], finding_id, file, category)
        except ConfigError:
            continue
        mark_finding_disposition(
            state,
            repo_id,
            record["run_id"],
            finding_id,
            disposition,
            note,
            file=file,
            category=category,
        )
        return finding_view(state, repo_id, branch, finding_id, env=env)
    raise ConfigError("finding not found")


def setup_preview(repo_path: Path, env: Mapping[str, str], *, hook: bool = True) -> SetupPlan:
    info = resolve_repo(repo_path)
    state = reject_inside_work_tree(state_dir(env), info.root, "state directory")
    # The plan itself is the authority for setup preview. ``state`` is resolved above
    # to apply the same outside-work-tree rule as the CLI.
    _ = state
    return plan_init(info, env, hook=hook)


def plan_digest(plan: SetupPlan) -> str:
    encoded = json.dumps(plan.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def setup_apply(repo_path: Path, env: Mapping[str, str], plan: SetupPlan, expected_digest: str) -> SetupPlan:
    info = resolve_repo(repo_path)
    if plan_digest(plan) != expected_digest:
        raise ConfigError("setup plan is stale; request a new preview")
    hook_step = next((step for step in plan.steps if step.item == "hook"), None)
    current = plan_init(info, env, hook=hook_step is None or hook_step.action != "skip")
    if plan.root != current.root or plan.slug != current.slug or plan_digest(current) != expected_digest:
        raise ConfigError("setup plan is stale; request a new preview")
    return apply_init(info, env, current)


def setup_apply_registered(
    state: Path,
    repo_id: str,
    env: Mapping[str, str] | None,
    plan: SetupPlan,
    expected_digest: str,
) -> dict[str, object]:
    with review_lock(state, repo_id, METADATA_LOCK_TIMEOUT):
        entry = _registered_entry(state, repo_id)
        local_env = _env_for_state(state, env)
        applied = setup_apply(Path(entry["path"]), local_env, plan, expected_digest)
        hook_step = next((step for step in plan.steps if step.item == "hook"), None)
        return {
            "applied": applied.to_dict(),
            **setup_view(state, repo_id, env=local_env, hook=hook_step is None or hook_step.action != "skip"),
        }
