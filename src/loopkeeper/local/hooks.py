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
import shlex
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import BinaryIO

from ..artifacts import read_resource_text
from ..errors import ConfigError, TrustError
from .config_identity import current_fingerprint
from .git import hook_git_env, locate_hook_repo, run_git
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


# Scopes that belong to this repository. ``worktree`` is ``git config --worktree``;
# a file pulled in with ``include.path`` from the repository config reports ``local``.
_LOCAL_SCOPES = ("local", "worktree", "command")


def resolve_hooks_dir(root: Path, *, allow_global: bool) -> tuple[Path | None, str | None]:
    """The directory git runs hooks from, or ``(None, reason)`` when installing there is refused.

    ``core.hooksPath`` set for this repository is used; one set only globally or
    system-wide is used only with *allow_global*. ``/dev/null`` and ``NUL`` mean
    hooks are disabled.
    """
    scoped = run_git(root, ["config", "--show-scope", "--get", "core.hooksPath"], allow_failure=True)
    if scoped and scoped.strip():
        scope, _, configured = scoped.rstrip("\n").partition("\t")
        if _is_disabled_sentinel(configured):
            return None, f"git hooks are disabled (core.hooksPath={configured.strip()})"
        if scope not in _LOCAL_SCOPES and not allow_global:
            return None, (
                f"core.hooksPath is set in {scope} git config, not for this repository; not installing there "
                "(pass --allow-global-hooks to opt in)"
            )
        expanded = (run_git(root, ["config", "--path", "--get", "core.hooksPath"], allow_failure=True) or "").strip()
        expanded = expanded or configured.strip()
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


def read_existing_hook(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        data = os.read(fd, MAX_EXISTING_HOOK_BYTES)
    finally:
        os.close(fd)
    return data.decode("utf-8", errors="replace")


# A line that runs ``loopkeeper hooks pre-push``: at the start of a shell command or after a
# control operator. A comment, or the words inside ``echo "..."``, do not run it. Tokenizing
# first is important: ``"$LOOPKEEPER_BIN hooks pre-push"`` is one command word, not a launcher
# variable followed by two arguments. A launcher may sit in front of the command (``env``,
# ``uvx``, ``uv run``, ``npx``, ``pipx run``, ``poetry run``, ``python -m``), and the program
# may be a variable (``"$LOOPKEEPER_BIN"``).
_SHELL_BOUNDARIES = frozenset((";", "&&", "||", "|", "(", ")"))
_SHELL_PREFIXES = frozenset(("if", "then", "do", "else", "elif", "!", "exec"))
_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_]\w*=")
_PYTHON_RE = re.compile(r"(?:.*/)?python3?$")
_VARIABLE_RE = re.compile(r"^\$(?:[A-Za-z_]\w*|\{[A-Za-z_]\w*\})$")


def _shell_words(line: str) -> list[str] | None:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return None


def _is_loopkeeper_program(word: str) -> bool:
    return word == "loopkeeper" or word.endswith("/loopkeeper") or bool(_VARIABLE_RE.fullmatch(word))


def _runs_loopkeeper_command(words: list[str]) -> bool:
    while words and words[0] in _SHELL_PREFIXES:
        words = words[1:]
    if not words:
        return False
    command = words
    basename = command[0].rsplit("/", 1)[-1]
    if basename == "env":
        command = command[1:]
        while command and _ENV_ASSIGNMENT_RE.match(command[0]):
            command = command[1:]
    elif basename in {"uvx", "npx"}:
        command = command[1:]
    elif basename in {"uv", "pipx", "poetry"} and len(command) >= 2 and command[1] == "run":
        command = command[2:]
    elif _PYTHON_RE.fullmatch(command[0]) and len(command) >= 3 and command[1] == "-m":
        command = command[2:]
    return len(command) >= 3 and _is_loopkeeper_program(command[0]) and command[1:3] == ["hooks", "pre-push"]


def runs_loopkeeper(text: str) -> bool:
    """True when a custom hook's text has a line that runs ``loopkeeper hooks pre-push`` (read, never executed)."""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        words = _shell_words(line)
        if words is None:
            continue
        command: list[str] = []
        for word in [*words, ";"]:
            if word in _SHELL_BOUNDARIES:
                if _runs_loopkeeper_command(command):
                    return True
                command = []
            else:
                command.append(word)
    return False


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
        if not force and not is_managed_hook(read_existing_hook(target)):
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
    """Parse git's pre-push stdin: one ``<local_ref> <local_sha> <remote_ref> <remote_sha>`` per line.

    The line is split from the right: git passes the push source expression as
    ``local_ref``, and that may contain spaces (``HEAD^{/fix bug}``).
    """
    refs: list[PushRef] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.rsplit(None, 3)
        if len(parts) != 4 or not all(_OBJECT_ID_RE.match(parts[i]) for i in (1, 3)):
            raise ConfigError(f"malformed pre-push input line: {line[:200]!r}")
        refs.append(PushRef(*parts))
    return refs


def read_push_input(stream: BinaryIO) -> str:
    """All of git's pre-push input, refusing more than MAX_PUSH_INPUT_BYTES bytes.

    Reading less would silently drop the refs after the cut, so an oversized
    input blocks the push instead. Bytes that are not UTF-8 (a ref name in
    another encoding) are replaced rather than failing the decode. A stream may
    return fewer bytes than asked before its end, so reads repeat until end of
    input or one byte past the cap.
    """
    data = bytearray()
    while len(data) <= MAX_PUSH_INPUT_BYTES:
        chunk = stream.read(MAX_PUSH_INPUT_BYTES + 1 - len(data))
        if not chunk:
            break
        data.extend(chunk)
    if len(data) > MAX_PUSH_INPUT_BYTES:
        raise ConfigError(f"pre-push input is larger than {MAX_PUSH_INPUT_BYTES} bytes; push fewer refs at once")
    return data.decode("utf-8", errors="replace")


def _resolve_commit(root: Path, rev: str, env: Mapping[str, str] | None = None) -> str | None:
    sha = run_git(root, ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"], allow_failure=True, env=env)
    return sha.strip() if sha and sha.strip() else None


def _configured_remote(root: Path, name: str | None, env: Mapping[str, str] | None = None) -> str | None:
    """*name* if it is a configured remote whose tracking refs have a valid name."""
    if not name or name.startswith("-"):
        return None
    if not run_git(root, ["config", "--get", f"remote.{name}.url"], allow_failure=True, env=env):
        return None
    valid = run_git(root, ["check-ref-format", f"refs/remotes/{name}/main"], allow_failure=True, env=env)
    return name if valid is not None else None


def exempt_remote(root: Path, remote: str | None, env: Mapping[str, str] | None = None) -> str | None:
    """The remote whose tracking refs may exempt a commit from review (spec 7.6a).

    The remote git is pushing to, when it is configured. With no remote named
    (the gate run directly) it is ``origin``. A push to a URL has none: nothing
    tells the gate what that URL already holds.
    """
    if remote is None:
        return _configured_remote(root, "origin", env)
    return _configured_remote(root, remote, env)


def base_candidates(root: Path, remote: str | None, env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Full ref names that may serve as the base (spec 7.6).

    Remote-tracking ``main`` and ``master`` of the remote being pushed to, plus
    ``upstream`` (the canonical project) when pushing elsewhere, then local
    ``refs/heads/main`` and ``refs/heads/master``. Another remote's state is never
    borrowed: a fork's ``origin/main`` must not count as base for a push to
    ``upstream``. A push to a URL or an unconfigured name has no candidates at
    all, since nothing tells the gate what that target holds. With no remote named
    (the gate run directly), ``origin`` stands in for it. Full names cannot be
    shadowed by a local branch or tag called ``origin/main``.
    """
    pushed = _configured_remote(root, "origin" if remote is None else remote, env)
    if remote is not None and pushed is None:
        return ()
    remotes = [pushed] if pushed else []
    upstream = _configured_remote(root, "upstream", env)
    if upstream and upstream not in remotes:
        remotes.append(upstream)
    names = [f"refs/remotes/{name}/{branch}" for name in remotes for branch in BASE_BRANCHES]
    names += [f"refs/heads/{branch}" for branch in BASE_BRANCHES]
    return tuple(names)


def expected_base(root: Path, sha: str, candidates: Sequence[str]) -> ExpectedBase | None:
    """The base that leaves the fewest commits to review (spec 7.6).

    Remote-tracking candidates are compared first, so a fork's stale ``main`` or
    an old ``master`` loses to an up-to-date ``upstream/main``. Local branches are
    used, in order, only when no remote-tracking candidate gives a merge base;
    they would otherwise let commits made on a local ``main`` count as base.
    """
    best: tuple[int, int, ExpectedBase] | None = None
    for index, candidate in enumerate(candidates):
        is_local = not candidate.startswith("refs/remotes/")
        if is_local and best is not None:
            break
        candidate_sha = _resolve_commit(root, candidate)
        if candidate_sha is None:
            continue
        merge_base = (run_git(root, ["merge-base", candidate_sha, sha], allow_failure=True) or "").strip()
        if not merge_base or merge_base == sha:
            continue
        if is_local:
            return ExpectedBase(ref=candidate, merge_base=merge_base)
        count = int((run_git(root, ["rev-list", "--count", f"{merge_base}..{sha}"]) or "0").strip() or 0)
        if best is None or count < best[0]:
            best = (count, index, ExpectedBase(ref=candidate, merge_base=merge_base))
    return best[2] if best else None


def already_on_remote(root: Path, sha: str, remote: str | None) -> str | None:
    """A tracking ref of *remote* that already contains *sha*, if any (spec 7.6a).

    Checked before choosing a base: a commit the remote already has adds nothing
    unreviewed, however stale the local ``main`` is.
    """
    if remote is None:
        return None
    listing = run_git(
        root,
        ["for-each-ref", "--contains", sha, "--format=%(refname)", f"refs/remotes/{remote}/"],
        allow_failure=True,
    )
    refs = [line for line in (listing or "").splitlines() if line and not line.endswith("/HEAD")]
    return refs[0] if refs else None


def _has_policy(root: Path, rev: str, env: Mapping[str, str] | None = None) -> bool:
    listing = run_git(root, ["ls-tree", rev, "--", POLICY_REL], allow_failure=True, env=env)
    return bool(listing and listing.strip())


def repo_opted_in(
    root: Path, candidates: Sequence[str], pushed_commits: Sequence[str], env: Mapping[str, str] | None = None
) -> bool:
    """True when the review policy is on any base candidate or in any pushed commit (spec 7.3a).

    Checking the pushed commits too keeps the gate on in a clone that has no base
    branch at all, such as ``git clone --single-branch --branch feature``.
    """
    revisions = [ref for ref in candidates if _resolve_commit(root, ref, env) is not None] + list(pushed_commits)
    return any(_has_policy(root, rev, env) for rev in revisions)


def _same_review_target(record: Mapping[str, object], head_sha: str, tree_sha: str, base: ExpectedBase) -> bool:
    """A committed review of this exact commit against the same merge base.

    The base ref and its tip are not compared. A committed review reads only
    ``merge_base...head`` and the policy and context at the merge base, so commits
    on the base after the merge base never reach the model: two bases (or two
    spellings of one) that share this merge base give byte-identical review input.
    ``test_bases_sharing_a_merge_base_give_identical_review_input`` pins this; if
    the diff ever depends on the base tip, the base tip must join this key.
    """
    return (
        record.get("head_sha") == head_sha
        and record.get("tree_sha") == tree_sha
        and record.get("trusted_revision") == base.merge_base
        and record.get("mode") == "committed"
    )


def record_fingerprint(record: Mapping[str, object]) -> str | None:
    """The configuration fingerprint a run record carries; None for a version 1 record, which has none."""
    config = record.get("config")
    if record.get("schema") == 2 and isinstance(config, Mapping) and isinstance(config.get("fingerprint"), str):
        return str(config["fingerprint"])
    return None


def passing_record(
    records: Sequence[Mapping[str, object]],
    *,
    head_sha: str,
    tree_sha: str,
    base: ExpectedBase,
    allow_p2: bool,
    config_fingerprint: str | None,
) -> Mapping[str, object] | None:
    """The newest review of this exact commit that lets it through and was made with the current configuration.

    *config_fingerprint* is the fingerprint the review about to run would have
    (``config_identity.current_fingerprint``). A review made with another
    configuration, or a version 1 record, which records none, never satisfies it,
    and neither does an unknown current configuration (``None``): a passing review
    by model A cannot authorize a push that requires model B (PRD 3.1 FR-03).
    """
    record = newest_passing_record(records, head_sha=head_sha, tree_sha=tree_sha, base=base, allow_p2=allow_p2)
    if record is None or config_fingerprint is None or record_fingerprint(record) != config_fingerprint:
        return None
    return record


def newest_passing_record(
    records: Sequence[Mapping[str, object]],
    *,
    head_sha: str,
    tree_sha: str,
    base: ExpectedBase,
    allow_p2: bool,
) -> Mapping[str, object] | None:
    """The newest completed review of this exact commit, if it lets the commit through (spec 7.7), whatever its configuration.

    Only the newest review counts: an older clean review never outweighs a newer
    one that found a P1 or was invalid. Runs that failed before the model
    answered (``status: "error"``) are not reviews and are passed over. A run that
    failed after the reply arrived (``status: "error-after-reply"``) counts as the
    newest review and never passes, so the hook reviews again. A run whose diff
    was truncated never passes: the model did not see the whole change.
    """
    for record in reversed(records):
        if record.get("status") == "error" or not _same_review_target(record, head_sha, tree_sha, base):
            continue
        counts = record.get("counts")
        passes = (
            isinstance(counts, Mapping)
            and record.get("valid") is True
            and record.get("verdict") not in (None, "UNKNOWN")
            and record.get("diff_truncated") is False
            and counts.get("p1") == 0
            and (allow_p2 or counts.get("p2") == 0)
        )
        return record if passes else None
    return None


def _why_not_passing(records: Sequence[Mapping[str, object]], head_sha: str, tree_sha: str, base: ExpectedBase) -> str:
    """Why the review the hook just ran did not pass. *records* are only runs created by that review."""
    for record in reversed(records):
        if _same_review_target(record, head_sha, tree_sha, base):
            if record.get("diff_truncated") is True:
                return (
                    "the change was larger than the review can read at once (diff or file list), so it "
                    "saw only part of it; split the change into smaller pushes"
                )
            counts = record.get("counts") if isinstance(record.get("counts"), Mapping) else {}
            return (
                f"run {record.get('run_id')}: status {record.get('status')}, valid {record.get('valid')}, "
                f"P1 {counts.get('p1')}, P2 {counts.get('p2')}"
            )
    for record in reversed(records):
        if record.get("error"):
            return f"run {record.get('run_id')} failed: {record.get('error')}"
    return "the review recorded no run; see the local-review message above"


def push_branch(push: PushRef) -> str | None:
    """The branch name a push updates, for the run record: the local branch, else the remote one.

    A name starting with "-" (git allows ``refs/heads/-x``) is not passed on, since
    it would read as an option; the run then keeps its default label.
    """
    for ref in (push.local_ref, push.remote_ref):
        name = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ""
        if name and not name.startswith("-"):
            return name
    return None


def _default_review(argv: Sequence[str]) -> int:
    from ..cli import main

    return main(list(argv))


def _say(message: str, *, error: bool = False) -> None:
    print(f"pre-push: {message}", file=sys.stderr if error else sys.stdout, flush=True)


def _gate_ref(
    root: Path,
    state: Path,
    repo_id: str,
    commit: str,
    candidates: Sequence[str],
    exempt: str | None,
    *,
    allow_p2: bool,
    review: ReviewRunner,
    branch: str | None = None,
    config_fingerprint: str | None = None,
) -> bool:
    short = commit[:7]
    on_remote = already_on_remote(root, commit, exempt)
    if on_remote is not None:
        _say(f"{short} is already on {on_remote}; nothing new to review.")
        return True
    base = expected_base(root, commit, candidates)
    if base is None:
        _say(
            f"no base to review {short} against (tried {', '.join(candidates)}); "
            "fetch the base branch or push a branch based on main",
            error=True,
        )
        return False
    tree = (run_git(root, ["rev-parse", f"{commit}^{{tree}}"]) or "").strip()
    if tree == (run_git(root, ["rev-parse", f"{base.merge_base}^{{tree}}"]) or "").strip():
        _say(f"{short} has no changes against {base.ref}; nothing to review.")
        return True
    records = list_runs(state, repo_id)
    if passing_record(
        records, head_sha=commit, tree_sha=tree, base=base, allow_p2=allow_p2, config_fingerprint=config_fingerprint
    ):
        _say(f"local Loopkeeper review already passed for {short} (base {base.ref}).")
        return True
    if config_fingerprint is not None and newest_passing_record(
        records, head_sha=commit, tree_sha=tree, base=base, allow_p2=allow_p2
    ):
        _say(
            f"a local Loopkeeper review of {short} passed, but with another model or settings "
            "(or before this version recorded them); reviewing again."
        )
    seen = {record.get("run_id") for record in records}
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
            *(["--branch", branch] if branch else []),
        ]
    )
    records = list_runs(state, repo_id)
    if passing_record(
        records, head_sha=commit, tree_sha=tree, base=base, allow_p2=allow_p2, config_fingerprint=config_fingerprint
    ):
        return True
    new_runs = [record for record in records if record.get("run_id") not in seen]
    reason = _why_not_passing(new_runs, commit, tree, base)
    _say(f"local Loopkeeper review did not record a passing result for {short} against {base.ref} ({reason}).", error=True)
    return False


def _opted_in_by_git_dir(cwd: Path, env: Mapping[str, str], remote: str | None, pushes: Sequence[PushRef]) -> bool:
    """The 7.3a check through git's own ``GIT_DIR``, for a repository whose work tree cannot be found."""
    git_env = hook_git_env(env)
    commits = [
        commit
        for push in pushes
        if not push.is_deletion
        for commit in [_resolve_commit(cwd, push.local_sha, git_env)]
        if commit
    ]
    return repo_opted_in(cwd, base_candidates(cwd, remote, git_env), commits, git_env)


def run_pre_push(
    cwd: Path,
    stdin_text: str,
    env: Mapping[str, str],
    *,
    remote: str | None = None,
    review: ReviewRunner = _default_review,
) -> int:
    """Gate one ``git push``. Returns 0 to allow it, 1 to block it.

    Order (spec 7.3 to 7.9b): skip variable, bare repository, repository not set
    up, direct pushes to ``main``, then each pushed ref: already on the remote,
    base, no changes, cached review, new review. The first ref without a passing
    review blocks the push, so no model call is spent on the rest.
    """
    if env.get("SKIP_LOOPKEEPER_PRE_PUSH") == "1":
        return 0
    pushes = parse_push_lines(stdin_text)
    try:
        bare, root = locate_hook_repo(cwd, env)
    except ConfigError:
        if not _opted_in_by_git_dir(cwd, env, remote, pushes):
            _say(f"no {POLICY_REL} in this repository; not set up for Loopkeeper, push allowed.")
            return 0
        raise
    if bare or root is None:
        return 0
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
    config_fingerprint = current_fingerprint(env, info.root)
    exempt = exempt_remote(info.root, remote)
    for push, commit in commits:
        if push.is_deletion:
            continue
        if remote is not None and exempt is None:
            _say(
                f"{remote} is not a configured remote, so Loopkeeper cannot tell what it already holds; "
                "add it with `git remote add` and push by name",
                error=True,
            )
            return 1
        if commit is None:
            _say(f"{push.local_ref} ({push.local_sha[:7]}) does not point to a commit", error=True)
            return 1
        if not _gate_ref(
            info.root,
            state,
            info.repo_id,
            commit,
            candidates,
            exempt,
            allow_p2=allow_p2,
            review=review,
            branch=push_branch(push),
            config_fingerprint=config_fingerprint,
        ):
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
        except Exception as exc:  # every failure is reported, with exit 2 (spec 7.15)
            result = InstallResult(installed=False, reason=f"{exc.__class__.__name__}: {exc}")
        if args.json:
            print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
        elif result.installed:
            print(f"installed pre-push hook: {result.target}")
        else:
            print(f"hooks install: not installed: {result.reason}", file=sys.stderr)
        return 0 if result.installed else 2
    remote = args.hook_args[0] if args.hook_args else None
    try:
        return run_pre_push(Path.cwd(), read_push_input(sys.stdin.buffer), os.environ, remote=remote)
    except (ConfigError, TrustError, OSError) as exc:
        _say(str(exc), error=True)
        return 1
    except Exception as exc:  # any other failure still blocks with a message (spec 7.9a)
        _say(f"unexpected {exc.__class__.__name__}: {exc}", error=True)
        return 1
