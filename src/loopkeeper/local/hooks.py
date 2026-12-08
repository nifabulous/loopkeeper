"""``loopkeeper hooks``: install the pre-push shim and run the pre-push gate (spec section 7).

Ported from player-stat-app ``scripts/install-git-hooks.js`` and
``scripts/pre-push-loopkeeper.sh``. The gate blocks what the JavaScript hook
blocked: direct pushes to ``main`` unless ``ALLOW_MAIN_PUSH=1``, any P1, and any
P2 unless ``ALLOW_P2_PUSH=1``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TextIO

from ..artifacts import read_resource_text
from ..errors import ConfigError, TrustError
from .git import locate_hook_repo, run_git
from .paths import reject_inside_work_tree, state_dir
from .registry import resolve_repo
from .runs import list_runs
from .workspace import MAX_DIFF_BYTES_LIMIT, POLICY_REL

MANAGED_MARKER = "# loopkeeper-managed-pre-push"
SHIM_RESOURCE = "local/pre-push.sh"
MAIN_REF = "refs/heads/main"
BASE_BRANCHES = ("main", "master")
MAX_EXISTING_HOOK_BYTES = 1_000_000
MAX_PUSH_INPUT_BYTES = 1_000_000

_OBJECT_ID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_ZERO_ID_RE = re.compile(r"^0+$")
_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")

ReviewRunner = Callable[[Sequence[str]], int]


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
# hooks pre-push (spec 7.3 to 7.9b)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PushRef:
    local_ref: str
    local_sha: str
    remote_ref: str
    remote_sha: str

    @property
    def is_deletion(self) -> bool:
        return bool(_ZERO_ID_RE.match(self.local_sha))


@dataclass(frozen=True)
class ExpectedBase:
    ref: str
    merge_base: str


def parse_push_lines(text: str) -> list[PushRef]:
    """Parse git's pre-push stdin: one ``<local_ref> <local_sha> <remote_ref> <remote_sha>`` per line."""
    refs: list[PushRef] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split()
        if len(parts) != 4 or not all(_OBJECT_ID_RE.match(parts[i]) for i in (1, 3)):
            raise ConfigError(f"malformed pre-push input line: {line[:200]!r}")
        refs.append(PushRef(*parts))
    return refs


def read_push_input(stream: TextIO) -> str:
    """All of git's pre-push input, refusing more than MAX_PUSH_INPUT_BYTES.

    Reading less would silently drop the refs after the cut, so an oversized
    input blocks the push instead.
    """
    text = stream.read(MAX_PUSH_INPUT_BYTES + 1)
    if len(text) > MAX_PUSH_INPUT_BYTES:
        raise ConfigError(f"pre-push input is larger than {MAX_PUSH_INPUT_BYTES} bytes; push fewer refs at once")
    return text


def _resolve_commit(root: Path, rev: str) -> str | None:
    sha = run_git(root, ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"], allow_failure=True)
    return sha.strip() if sha and sha.strip() else None


def base_candidates(root: Path, remote: str | None) -> tuple[str, ...]:
    """Full ref names to try as the base, remote-tracking first (spec 7.6).

    Full names cannot be shadowed by a local branch or tag called ``origin/main``.
    The remote being pushed to comes first, then ``origin``; local branches come
    last, because commits made on a local ``main`` by mistake are not reviewed yet.
    """
    remotes: list[str] = []
    for name in (remote, "origin"):
        if name and _REMOTE_NAME_RE.match(name) and name not in remotes:
            if run_git(root, ["config", "--get", f"remote.{name}.url"], allow_failure=True):
                remotes.append(name)
    names = [f"refs/remotes/{name}/{branch}" for name in remotes for branch in BASE_BRANCHES]
    names += [f"refs/heads/{branch}" for branch in BASE_BRANCHES]
    return tuple(names)


def expected_base(root: Path, sha: str, candidates: Sequence[str]) -> ExpectedBase | None:
    """First candidate whose merge base with *sha* exists and differs from *sha*."""
    for candidate in candidates:
        candidate_sha = _resolve_commit(root, candidate)
        if candidate_sha is None:
            continue
        merge_base = (run_git(root, ["merge-base", candidate_sha, sha], allow_failure=True) or "").strip()
        if merge_base and merge_base != sha:
            return ExpectedBase(ref=candidate, merge_base=merge_base)
    return None


def already_on_remote_base(root: Path, sha: str, candidates: Sequence[str]) -> str | None:
    """The pushed remote's tracking base that already contains *sha*, if any (spec 7.6a).

    Only the first remote in *candidates* counts (the remote being pushed to, else
    ``origin``): a commit on a fork's ``main`` is not already on ``upstream``.
    """
    remote_refs = [ref for ref in candidates if ref.startswith("refs/remotes/")]
    if not remote_refs:
        return None
    prefix = "/".join(remote_refs[0].split("/")[:3]) + "/"
    for ref in remote_refs:
        if not ref.startswith(prefix) or _resolve_commit(root, ref) is None:
            continue
        if run_git(root, ["merge-base", "--is-ancestor", sha, ref], allow_failure=True) is not None:
            return ref
    return None


def _has_policy(root: Path, rev: str) -> bool:
    listing = run_git(root, ["ls-tree", rev, "--", POLICY_REL], allow_failure=True)
    return bool(listing and listing.strip())


def repo_opted_in(root: Path, candidates: Sequence[str], pushed_commits: Sequence[str]) -> bool:
    """True when the review policy is on any base candidate or in any pushed commit (spec 7.3a).

    Checking the pushed commits too keeps the gate on in a clone that has no base
    branch at all, such as ``git clone --single-branch --branch feature``.
    """
    revisions = [ref for ref in candidates if _resolve_commit(root, ref) is not None] + list(pushed_commits)
    return any(_has_policy(root, rev) for rev in revisions)


def _same_review_target(record: Mapping[str, object], head_sha: str, tree_sha: str, base: ExpectedBase) -> bool:
    return (
        record.get("head_sha") == head_sha
        and record.get("tree_sha") == tree_sha
        and record.get("base_ref") == base.ref
        and record.get("trusted_revision") == base.merge_base
        and record.get("mode") == "committed"
    )


def passing_record(
    records: Sequence[Mapping[str, object]],
    *,
    head_sha: str,
    tree_sha: str,
    base: ExpectedBase,
    allow_p2: bool,
) -> Mapping[str, object] | None:
    """Newest completed run that lets this exact commit through (spec 7.7).

    A run whose diff was truncated never passes: the model did not see the whole change.
    """
    for record in reversed(records):
        counts = record.get("counts")
        if not isinstance(counts, Mapping) or not _same_review_target(record, head_sha, tree_sha, base):
            continue
        if (
            record.get("valid") is True
            and record.get("verdict") not in (None, "UNKNOWN")
            and record.get("diff_truncated") is False
            and counts.get("p1") == 0
            and (allow_p2 or counts.get("p2") == 0)
        ):
            return record
    return None


def _why_not_passing(records: Sequence[Mapping[str, object]], head_sha: str, tree_sha: str, base: ExpectedBase) -> str:
    for record in reversed(records):
        if _same_review_target(record, head_sha, tree_sha, base):
            if record.get("diff_truncated") is True:
                return (
                    f"the diff was larger than {MAX_DIFF_BYTES_LIMIT} bytes, so the review saw only part of it; "
                    "split the change into smaller pushes"
                )
            counts = record.get("counts") if isinstance(record.get("counts"), Mapping) else {}
            return (
                f"latest run {record.get('run_id')}: status {record.get('status')}, valid {record.get('valid')}, "
                f"P1 {counts.get('p1')}, P2 {counts.get('p2')}"
            )
    return "no run was recorded"


def _default_review(argv: Sequence[str]) -> int:
    from ..cli import main

    return main(list(argv))


def _say(message: str, *, error: bool = False) -> None:
    print(f"pre-push: {message}", file=sys.stderr if error else sys.stdout)


def _gate_ref(
    root: Path,
    state: Path,
    repo_id: str,
    commit: str,
    candidates: Sequence[str],
    *,
    allow_p2: bool,
    review: ReviewRunner,
) -> bool:
    short = commit[:7]
    tree = (run_git(root, ["rev-parse", f"{commit}^{{tree}}"]) or "").strip()
    base = expected_base(root, commit, candidates)
    if base is None:
        on_remote = already_on_remote_base(root, commit, candidates)
        if on_remote is not None:
            _say(f"{short} is already on {on_remote}; nothing new to review.")
            return True
        _say(
            f"no base to review {short} against (tried {', '.join(candidates)}); "
            "fetch the base branch or push a branch based on main",
            error=True,
        )
        return False
    if passing_record(list_runs(state, repo_id), head_sha=commit, tree_sha=tree, base=base, allow_p2=allow_p2):
        _say(f"local Loopkeeper review already passed for {short} (base {base.ref}).")
        return True
    _say(f"running local Loopkeeper review for {short} against {base.ref}...")
    gate = "--fail-on-p1" if allow_p2 else "--fail-on-p2"
    review(
        [
            "local-review",
            "--repo",
            str(root),
            "--committed",
            "--base",
            base.ref,
            "--head",
            commit,
            "--max-diff-bytes",
            str(MAX_DIFF_BYTES_LIMIT),
            "--trigger",
            "hook",
            gate,
        ]
    )
    records = list_runs(state, repo_id)
    if passing_record(records, head_sha=commit, tree_sha=tree, base=base, allow_p2=allow_p2):
        return True
    reason = _why_not_passing(records, commit, tree, base)
    _say(f"local Loopkeeper review did not record a passing result for {short} against {base.ref} ({reason}).", error=True)
    return False


def run_pre_push(
    cwd: Path,
    stdin_text: str,
    env: Mapping[str, str],
    *,
    remote: str | None = None,
    review: ReviewRunner = _default_review,
) -> int:
    """Gate one ``git push``. Returns 0 to allow it, 1 to block it.

    Order (spec 7.3 to 7.9a): skip variable, bare repository, repository not set
    up, direct pushes to ``main``, then each pushed ref. The first ref without a
    passing review blocks the push, so no model call is spent on the rest.
    """
    if env.get("SKIP_LOOPKEEPER_PRE_PUSH") == "1":
        return 0
    bare, root = locate_hook_repo(cwd, env)
    if bare or root is None:
        return 0
    pushes = parse_push_lines(stdin_text)
    info = resolve_repo(root)
    candidates = base_candidates(info.root, remote)
    commits: list[tuple[PushRef, str | None]] = [
        (push, None if push.is_deletion else _resolve_commit(info.root, push.local_sha)) for push in pushes
    ]
    if not repo_opted_in(info.root, candidates, [commit for _, commit in commits if commit]):
        _say(f"{info.slug} has no {POLICY_REL}; not set up for Loopkeeper, push allowed.")
        return 0
    if env.get("ALLOW_MAIN_PUSH") != "1":
        for push in pushes:
            if MAIN_REF in (push.local_ref, push.remote_ref):
                _say(
                    "direct pushes to main are blocked; push a feature branch and open a PR "
                    "(set ALLOW_MAIN_PUSH=1 to override).",
                    error=True,
                )
                return 1
    state = reject_inside_work_tree(state_dir(env), info.root, "state directory")
    allow_p2 = env.get("ALLOW_P2_PUSH") == "1"
    for push, commit in commits:
        if push.is_deletion:
            continue
        if commit is None:
            _say(f"{push.local_ref} ({push.local_sha[:7]}) does not point to a commit", error=True)
            return 1
        if not _gate_ref(info.root, state, info.repo_id, commit, candidates, allow_p2=allow_p2, review=review):
            return 1
    return 0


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
    pre_push = sub.add_parser("pre-push", help="the pre-push gate (run by the installed hook)")
    pre_push.add_argument("hook_args", nargs="*", help="remote name and URL, passed by git; the remote picks the base branch")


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
    remote = args.hook_args[0] if args.hook_args else None
    try:
        return run_pre_push(Path.cwd(), read_push_input(sys.stdin), os.environ, remote=remote)
    except (ConfigError, TrustError, OSError) as exc:
        _say(str(exc), error=True)
        return 1
