"""``loopkeeper init`` and ``loopkeeper status`` (PRD 3.1 FR-07, spec section 8).

``status`` is a readiness checklist: what is installed, what is merged, and whether pushes are
actually gated (``protection``). ``init`` makes the repository ready as far as it can without
touching history: it creates the two starter files if they are missing (never overwriting),
installs the managed pre-push hook (never replacing a custom one), and registers the repository.
It never stages, commits, switches branch or pushes; the starter files take effect only after
they are committed and merged into the base branch, because reviews read them from the merge base.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ..artifacts import read_resource_text
from ..errors import ConfigError, TrustError
from .config_identity import config_file_url_secrets, effective_api_url, url_secrets, without_url_userinfo
from .credentials import resolve_local_settings
from .git import run_git
from .hooks import (
    SHIM_RESOURCE,
    install_pre_push,
    is_managed_hook,
    read_existing_hook,
    resolve_hooks_dir,
    runs_loopkeeper,
)
from .locks import METADATA_LOCK_TIMEOUT, review_lock
from .paths import config_file, default_trust_key_file, reject_inside_work_tree, state_dir
from .registry import RepoInfo, load_registry, register, resolve_repo
from .runs import list_runs, redact_error
from .workspace import (
    CONTEXT_LIST_REL,
    MAX_INPUT_BYTES,
    POLICY_REL,
    BaseRef,
    load_trust_key,
    read_context_entries,
    read_trusted_blob,
    resolve_base,
)

OK = "ok"
MISSING = "missing"
WAITING = "waiting-for-merge"
INFO = "info"

STARTERS = (
    (POLICY_REL, "local/review-policy.md"),
    (CONTEXT_LIST_REL, "local/context-files.txt"),
)
PROTECTIONS = ("active", "blocked", "inactive", "waiting-for-merge", "unprotected")
HOOK_COMMAND = 'loopkeeper hooks pre-push "$@"'
BOOTSTRAP = (
    "commit it and merge it into the base branch: reviews read it from the merge base. The pre-push hook refuses "
    "the push of the branch that adds it until then, so push that branch once with SKIP_LOOPKEEPER_PRE_PUSH=1"
)


@dataclass(frozen=True)
class Item:
    """One line of the checklist: ``status`` is ok, missing, waiting-for-merge or info."""

    name: str
    status: str
    reason: str
    hint: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {"item": self.name, "status": self.status, "reason": self.reason, "hint": self.hint}


@dataclass(frozen=True)
class Status:
    slug: str
    root: str
    base_ref: str | None
    head_sha: str | None
    trusted_revision: str | None
    protection: str
    protection_reason: str
    items: tuple[Item, ...] = field(default_factory=tuple)

    def item(self, name: str) -> Item:
        return next(item for item in self.items if item.name == name)

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.slug,
            "root": self.root,
            "base_ref": self.base_ref,
            "head_sha": self.head_sha,
            "trusted_revision": self.trusted_revision,
            "protection": self.protection,
            "protection_reason": self.protection_reason,
            "items": [item.to_dict() for item in self.items],
        }


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------


def _short(sha: str | None) -> str:
    return (sha or "")[:7]


def _in_tree(root: Path, rel: str) -> bool:
    """A regular file is in the working tree (a symlink, a folder or a dangling link is not a usable file)."""
    path = root / rel
    return path.is_file() and not path.is_symlink()


def _trusted_revision(root: Path) -> tuple[BaseRef | None, str | None, str | None, str | None]:
    """``(base, head_sha, trusted_revision, problem)``; the revision is the merge base of the base and HEAD."""
    head = (run_git(root, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], allow_failure=True) or "").strip() or None
    if head is None:
        return None, None, None, "the repository has no commits yet"
    try:
        base = resolve_base(root, None)
    except ConfigError as exc:
        return None, head, None, str(exc)
    merge_base = (run_git(root, ["merge-base", base.sha, head], allow_failure=True) or "").strip()
    if not merge_base:
        return base, head, None, f"HEAD shares no history with {base.ref}"
    return base, head, merge_base, None


def _policy_item(
    root: Path, revision: str | None, head: str | None, problem: str | None, base: BaseRef | None
) -> tuple[Item, int, bool]:
    """The policy row, the policy's size at the trusted revision (0 when unusable), and whether HEAD holds it."""
    on_branch = False
    if head is not None:
        try:
            on_branch = read_trusted_blob(root, head, POLICY_REL, required=False) is not None
        except (ConfigError, TrustError):
            on_branch = False
    if os.path.lexists(root / POLICY_REL) and not _in_tree(root, POLICY_REL):
        item = Item("policy", MISSING, f"{POLICY_REL} exists but is not a regular file", "replace it with a plain file")
        return item, 0, on_branch
    if revision is None:
        item = Item(
            "policy",
            MISSING,
            f"cannot tell what the review would trust: {problem}",
            "fetch or create the branch you merge into (main), then run `loopkeeper status` again",
        )
        return item, 0, on_branch
    try:
        # The policy comes first in the shared budget, so it may use all of it (a review reads it the same way).
        blob = read_trusted_blob(root, revision, POLICY_REL, required=False, max_bytes=MAX_INPUT_BYTES)
    except (ConfigError, TrustError) as exc:
        return Item("policy", MISSING, str(exc), f"fix {POLICY_REL} on the base branch"), 0, on_branch
    if blob is not None:
        reason = f"present at {_short(revision)} (merge base with {base.ref if base else 'the base'})"
        return Item("policy", OK, reason), len(blob.content), on_branch
    if _in_tree(root, POLICY_REL) or on_branch:
        where = "committed on this branch" if on_branch else "in the working tree"
        return Item("policy", WAITING, f"{POLICY_REL} is {where} but not at {_short(revision)}", BOOTSTRAP), 0, on_branch
    item = Item("policy", MISSING, f"{POLICY_REL} does not exist", "run `loopkeeper init`, then commit and merge the file")
    return item, 0, on_branch


def _context_items(root: Path, revision: str | None, policy_bytes: int) -> tuple[Item, Item]:
    if revision is None:
        unknown = "not checked: the trusted revision is unknown"
        return Item("context_list", MISSING, unknown), Item("context_entries", MISSING, unknown)
    try:
        listing = read_trusted_blob(root, revision, CONTEXT_LIST_REL, required=False)
    except (ConfigError, TrustError) as exc:
        return Item("context_list", MISSING, str(exc)), Item("context_entries", MISSING, "not checked: the list is unusable")
    if listing is None:
        if _in_tree(root, CONTEXT_LIST_REL):
            waiting = Item(
                "context_list",
                WAITING,
                f"{CONTEXT_LIST_REL} is in the working tree but not at {_short(revision)}",
                "commit it and merge it into the base branch",
            )
            return waiting, Item("context_entries", WAITING, "not checked until the list is merged")
        return Item("context_list", OK, "none (optional)"), Item("context_entries", OK, "nothing is listed")
    try:
        entries = read_context_entries(root, revision)
    except (ConfigError, TrustError) as exc:
        return Item("context_list", MISSING, str(exc)), Item("context_entries", MISSING, "not checked: the list is unusable")
    listed = Item("context_list", OK, f"present at {_short(revision)} with {len(entries)} entries")
    absent: list[str] = []
    remaining = MAX_INPUT_BYTES - policy_bytes  # the policy and every context file share one budget, as in a review
    for entry in entries:
        try:
            blob = read_trusted_blob(root, revision, entry, required=False, max_bytes=remaining)
        except (ConfigError, TrustError) as exc:
            hint = f"shrink {entry} or the other trusted files, or remove it from the list"
            return listed, Item("context_entries", MISSING, str(exc), hint)
        if blob is None:
            absent.append(entry)
        else:
            remaining -= len(blob.content)
    if not absent:
        return listed, Item("context_entries", OK, f"all {len(entries)} listed files exist at {_short(revision)}")
    if all(_in_tree(root, name) for name in absent):
        return listed, Item(
            "context_entries",
            WAITING,
            f"in the working tree but not at {_short(revision)}: {', '.join(absent)}",
            "commit them and merge them into the base branch",
        )
    return listed, Item(
        "context_entries",
        MISSING,
        f"listed but missing at {_short(revision)}: {', '.join(absent)}",
        f"add the files to the base branch or remove them from {CONTEXT_LIST_REL}",
    )


def _hook_item(root: Path) -> Item:
    hooks_dir, why = resolve_hooks_dir(root, allow_global=True)
    if hooks_dir is None:
        return Item("hook", MISSING, why or "git hooks are unavailable here", "enable hooks, then run `loopkeeper hooks install`")
    target = hooks_dir / "pre-push"
    install = "run `loopkeeper init` or `loopkeeper hooks install`"
    if target.is_symlink():
        return Item("hook", MISSING, f"{target} is a symlink and is never followed", "remove the link, then " + install)
    if not os.path.lexists(target):
        return Item("hook", MISSING, f"no pre-push hook in {hooks_dir}", install)
    if not target.is_file():
        return Item("hook", MISSING, f"{target} is not a regular file", install)
    try:
        text = read_existing_hook(target)
    except OSError as exc:
        return Item("hook", MISSING, f"{target} cannot be read ({exc.__class__.__name__})", install)
    managed = is_managed_hook(text)
    if not managed and not runs_loopkeeper(text):
        return Item(
            "hook",
            MISSING,
            f"custom pre-push hook at {target} does not run Loopkeeper",
            f"add `{HOOK_COMMAND}` to it, or replace it with `loopkeeper hooks install --force`",
        )
    if not os.access(target, os.X_OK):
        return Item("hook", MISSING, f"{target} is not executable, so git skips it", f"run `chmod +x {target}`")
    if managed:
        return Item("hook", OK, f"managed hook installed at {target}")
    return Item("hook", OK, f"custom hook at {target} runs `loopkeeper hooks pre-push`")


def _state_items(root: Path, env: Mapping[str, str]) -> tuple[Item, Item]:
    key_path = default_trust_key_file(env)
    try:
        reject_inside_work_tree(key_path, root, "trust key file")
        key = load_trust_key(key_path, create=False, repair_mode=False)
        key_item = (
            Item("trust_key", OK, "not created yet; the first review makes it")
            if key is None
            else Item("trust_key", OK, f"valid at {key_path}")
        )
    except (ConfigError, TrustError, OSError) as exc:
        key_item = Item("trust_key", MISSING, str(exc), "fix or remove the key file; a new one is made on the next review")
    state = state_dir(env)
    try:
        resolved = reject_inside_work_tree(state, root, "state directory")
        if resolved.exists() and not resolved.is_dir():
            raise ConfigError(f"state directory is not a directory: {resolved}")
        probe = resolved
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        if not os.access(probe, os.W_OK | os.X_OK):
            raise ConfigError(f"state directory is not writable: {probe}")
        state_item = Item("state", OK, f"{resolved}" + ("" if resolved.exists() else " (created on first use)"))
    except ConfigError as exc:
        state_item = Item("state", MISSING, str(exc), "set LOOPKEEPER_STATE_DIR to a writable folder outside the repository")
    return key_item, state_item


def _credentials_item(root: Path, env: Mapping[str, str], secrets: list[str | None]) -> Item:
    try:
        local = resolve_local_settings({}, env, config_file(env), root)
        if local.model is None:
            return Item("credentials", MISSING, "no model is bound", 'set LOOPKEEPER_MODEL, or "model" in the local config')
        if local.api_key is None:
            return Item(
                "credentials",
                MISSING,
                f"model {local.model} is bound but there is no API key",
                'set LOOPKEEPER_API_KEY, or "api_key_file" in the local config',
            )
        url = without_url_userinfo(effective_api_url(local.settings.api_style, local.settings.api_base_url))
    except (ConfigError, TrustError, ValueError) as exc:
        return Item("credentials", MISSING, redact_error(exc, secrets), "fix the setting, then run `loopkeeper status` again")
    return Item("credentials", OK, f"model {local.model}, API key from {local.api_key_source}, endpoint {url}")


def _registration_item(state: Path, info: RepoInfo) -> Item:
    try:
        repos = load_registry(state)
    except ConfigError as exc:
        return Item("registered", MISSING, str(exc))
    if info.repo_id in repos:
        return Item("registered", OK, f"as {repos[info.repo_id]['slug']}")
    return Item("registered", MISSING, "this repository is not in the registry", "run `loopkeeper init`")


def _last_run_item(state: Path, info: RepoInfo) -> Item:
    try:
        runs = list_runs(state, info.repo_id)
    except ConfigError as exc:
        return Item("last_run", MISSING, str(exc), "repair or remove the run directory it names")
    if not runs:
        return Item("last_run", INFO, "no review has been recorded yet")
    run = runs[-1]
    counts = run.get("counts") if isinstance(run.get("counts"), dict) else {}
    config = run.get("config") if isinstance(run.get("config"), dict) else {}
    model = f", model {config['model']}" if config.get("model") else ""
    return Item(
        "last_run",
        INFO,
        f"{run.get('run_id')}: {run.get('status')}, verdict {run.get('verdict')}, P1 {counts.get('p1')}, "
        f"P2 {counts.get('p2')}, commit {_short(str(run.get('head_sha') or ''))} on {run.get('branch')}{model}",
    )


def _guarded(name: str, secrets: list[str | None], build: Callable[[], Item]) -> Item:
    """One checklist row; a failure of its own (an unreadable file, a permission error) is that row's reason."""
    try:
        return build()
    except (ConfigError, TrustError, ValueError, OSError) as exc:
        return Item(name, MISSING, f"could not be checked: {redact_error(exc, secrets)}")


def _protection(items: dict[str, Item], *, on_branch: bool = False) -> tuple[str, str]:
    """Whether pushes are actually gated, as one word and a reason (installed tooling is not protection).

    ``active``: a push is reviewed with the merged policy. ``blocked``: the hook is there, but every review
    would fail, so every push is refused. ``inactive``: no hook runs Loopkeeper. ``waiting-for-merge`` and
    ``unprotected``: the policy is not at the merge base, so what the hook does depends on where it is.
    """
    policy, entries, hook, context_list = items["policy"], items["context_entries"], items["hook"], items["context_list"]
    if policy.status == WAITING:
        if on_branch:
            return (
                "waiting-for-merge",
                "the policy is committed on this branch but not merged into the base branch: with the hook installed, "
                "pushes of this branch are refused until it is (its review cannot read the policy from the merge base)",
            )
        return "waiting-for-merge", "the policy is only in the working tree, so the hook lets every push through"
    if policy.status != OK:
        return "unprotected", "no trusted policy at the merge base: the hook lets every push through"
    if hook.status != OK:
        return "inactive", "the policy is merged but no hook runs Loopkeeper, so pushes are not gated"
    if entries.status == MISSING or (entries.status == WAITING and context_list.status == OK):
        return (
            "blocked",
            "the policy is merged but its listed context files are not all at the merge base, "
            "so every review fails and every push is refused",
        )
    return "active", "pushes are gated by a review made with the merged policy"


def collect_status(info: RepoInfo, env: Mapping[str, str]) -> Status:
    root = info.root
    secrets: list[str | None] = [
        env.get("LOOPKEEPER_API_KEY", "").strip() or None,
        *config_file_url_secrets(env),
        *url_secrets(env.get("LOOPKEEPER_API_BASE_URL")),
    ]
    base, head, revision, problem = _trusted_revision(root)
    state = state_dir(env)
    policy, policy_bytes, on_branch = _policy_item(root, revision, head, problem, base)
    context_list, context_entries = _context_items(root, revision, policy_bytes)
    key_item, state_item = _state_items(root, env)
    items = [
        policy,
        context_list,
        context_entries,
        _guarded("hook", secrets, lambda: _hook_item(root)),
        key_item,
        state_item,
        _guarded("credentials", secrets, lambda: _credentials_item(root, env, secrets)),
        _guarded("registered", secrets, lambda: _registration_item(state, info)),
        _guarded("last_run", secrets, lambda: _last_run_item(state, info)),
    ]
    protection, why = _protection({item.name: item for item in items}, on_branch=on_branch)
    return Status(
        slug=info.slug,
        root=str(root),
        base_ref=base.ref if base else None,
        head_sha=head,
        trusted_revision=revision,
        protection=protection,
        protection_reason=why,
        items=tuple(items),
    )


def render_status(status: Status) -> str:
    lines = [f"{status.slug} ({status.root})", f"protection: {status.protection}: {status.protection_reason}", ""]
    width = max(len(item.name) for item in status.items)
    for item in status.items:
        lines.append(f"{item.status:<18} {item.name:<{width}}  {item.reason}")
        if item.hint and item.status not in (OK, INFO):
            lines.append(f"{'':<18} {'':<{width}}  next: {item.hint}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# init
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    """One thing ``init`` does or leaves alone. ``action`` is create, present, install, update,
    preserve, unavailable, skip, register or registered."""

    item: str
    action: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"item": self.item, "action": self.action, "detail": self.detail}


@dataclass(frozen=True)
class SetupPlan:
    slug: str
    root: str
    steps: tuple[Step, ...]

    def to_dict(self) -> dict[str, object]:
        return {"repo": self.slug, "root": self.root, "steps": [step.to_dict() for step in self.steps]}


def _hook_step(root: Path) -> Step:
    hooks_dir, why = resolve_hooks_dir(root, allow_global=False)
    if hooks_dir is None:
        return Step("hook", "unavailable", f"{why}; `loopkeeper hooks install --allow-global-hooks` can opt in")
    target = hooks_dir / "pre-push"
    if target.is_symlink():
        return Step("hook", "preserve", f"{target} is a symlink; it is never followed or replaced")
    if not os.path.lexists(target):
        return Step("hook", "install", str(target))
    if not target.is_file():
        return Step("hook", "preserve", f"{target} is not a regular file")
    try:
        text = read_existing_hook(target)
    except OSError as exc:
        return Step("hook", "preserve", f"{target} cannot be read ({exc.__class__.__name__})")
    if is_managed_hook(text):
        if text != read_resource_text(SHIM_RESOURCE):
            # The marker lines make a hook "managed", but a developer may have added checks below them.
            return Step(
                "hook",
                "preserve",
                f"{target} is a managed hook with changes of its own and is left as it is; "
                "`loopkeeper hooks install` replaces it with the current one",
            )
        if not os.access(target, os.X_OK):
            return Step("hook", "update", f"{target} is not executable, so git skips it")
        return Step("hook", "present", str(target))
    if runs_loopkeeper(text):
        return Step("hook", "present", f"{target} is a custom hook that already runs `loopkeeper hooks pre-push`")
    return Step(
        "hook",
        "preserve",
        f"{target} is a custom hook and is left as it is; add `{HOOK_COMMAND}` to it, or run `loopkeeper hooks install --force`",
    )


def _check_folders(root: Path, rel: str) -> None:
    """Refuse to create *rel* below a symlinked folder."""
    current = root
    for part in Path(rel).parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise ConfigError(f"refusing to write through a symlinked folder: {current}")


def _tracked(root: Path, rel: str) -> bool:
    return bool((run_git(root, ["ls-files", "--", rel], allow_failure=True) or "").strip())


def _file_step(root: Path, rel: str) -> Step:
    if os.path.lexists(root / rel):
        return Step("file", "present", rel)
    if _tracked(root, rel):
        return Step("file", "present", f"{rel} (tracked but missing from the working tree; restore it with `git checkout -- {rel}`)")
    _check_folders(root, rel)
    return Step("file", "create", rel)


def plan_init(info: RepoInfo, env: Mapping[str, str], *, hook: bool = True) -> SetupPlan:
    """What ``init`` would do, without doing or writing anything (``--dry-run`` prints this).

    It makes every refusal ``init`` would make, so a dry run that succeeds is a run that will.
    """
    root = info.root
    reject_inside_work_tree(state_dir(env), root, "state directory")
    steps = [_file_step(root, rel) for rel, _resource in STARTERS]
    steps.append(_hook_step(root) if hook else Step("hook", "skip", "--no-hook"))
    registered = info.repo_id in load_registry(state_dir(env))
    steps.append(Step("registry", "registered" if registered else "register", info.slug))
    return SetupPlan(slug=info.slug, root=str(root), steps=tuple(steps))


def _create_starter(root: Path, rel: str, resource: str) -> None:
    """Create *rel* from its starter resource; never overwrite, never write through a symlinked folder."""
    _check_folders(root, rel)
    current = root
    for part in Path(rel).parts[:-1]:
        current = current / part
        try:
            current.mkdir(exist_ok=True)
        except OSError as exc:
            raise ConfigError(f"cannot create the folder {current}: {exc.strerror or exc.__class__.__name__}") from None
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(root / rel, flags, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(read_resource_text(resource))


def apply_init(info: RepoInfo, env: Mapping[str, str], plan: SetupPlan) -> SetupPlan:
    """Carry out *plan*; returns the steps as they ended up.

    A file another run created first is ``present``, and a hook that cannot be written is ``preserve``
    with the reason: the rest of the setup still happens.
    """
    root = info.root
    state = reject_inside_work_tree(state_dir(env), root, "state directory")
    done: list[Step] = []
    for step in plan.steps:
        if step.item == "file" and step.action == "create":
            try:
                _create_starter(root, step.detail, dict(STARTERS)[step.detail])
            except FileExistsError:
                step = Step("file", "present", step.detail)
            except OSError as exc:
                raise ConfigError(f"cannot create {step.detail}: {exc.strerror or exc.__class__.__name__}") from None
        elif step.item == "hook" and step.action in ("install", "update"):
            try:
                result = install_pre_push(root)
            except OSError as exc:
                step = Step("hook", "preserve", f"the hook could not be written ({exc.strerror or exc.__class__.__name__})")
            else:
                if not result.installed:
                    step = Step("hook", "preserve", result.reason or "the hook was not installed")
        elif step.item == "registry" and step.action == "register":
            register(state, info)
        done.append(step)
    return SetupPlan(slug=plan.slug, root=plan.root, steps=tuple(done))


_VERBS = {
    "create": ("create", "created"),
    "install": ("install", "installed"),
    "update": ("update", "updated"),
    "register": ("register", "registered"),
}


def render_init(plan: SetupPlan, *, dry_run: bool, left: tuple[Item, ...], status: Status | None) -> str:
    lines = [f"{plan.slug} ({plan.root})", ""]
    for step in plan.steps:
        verb = _VERBS.get(step.action)
        word = (verb[0] if dry_run else verb[1]) if verb else step.action
        prefix = "would " if dry_run and verb else ""
        lines.append(f"  {prefix}{word:<12} {step.item:<9} {step.detail}")
    if dry_run:
        lines += ["", "dry run: nothing was written."]
        return "\n".join(lines)
    lines.append("")
    lines.append("Nothing was committed, staged or pushed.")
    if left:
        lines += ["", "Still to do:"]
        for number, item in enumerate(left, 1):
            lines.append(f"  {number}. {item.name}: {item.reason}")
            if item.hint:
                lines.append(f"     {item.hint}")
    if status is not None:
        lines += ["", f"protection: {status.protection}: {status.protection_reason}"]
    return "\n".join(lines)


def _left_to_do(status: Status) -> tuple[Item, ...]:
    return tuple(item for item in status.items if item.status in (MISSING, WAITING))


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def add_init_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", default=None, help="path inside the repository (default: current directory)")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true", help="show what would be done; write nothing")
    parser.add_argument("--no-hook", dest="no_hook", action="store_true", help="do not install the pre-push hook")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")


def add_status_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", default=None, help="path inside the repository (default: current directory)")
    parser.add_argument("--json", action="store_true", help="print the checklist as JSON")


def _run(name: str, body: Callable[[], int]) -> int:
    """Run a command; an error is printed in one line before it is re-raised for its exit code."""
    try:
        return body()
    except (ConfigError, TrustError, PermissionError, OSError) as exc:
        print(f"{name}: {exc}", file=sys.stderr)
        raise


def cmd_init(args: argparse.Namespace) -> int:
    def body() -> int:
        env = dict(os.environ)
        info = resolve_repo(Path(args.repo) if args.repo else Path.cwd())
        if args.dry_run:
            plan = plan_init(info, env, hook=not args.no_hook)
            if args.json:
                print(json.dumps({**plan.to_dict(), "dry_run": True}, indent=2, sort_keys=True))
            else:
                print(render_init(plan, dry_run=True, left=(), status=None))
            return 0
        state = state_dir(env)
        with review_lock(state, info.repo_id, METADATA_LOCK_TIMEOUT):
            plan = plan_init(info, env, hook=not args.no_hook)
            result = apply_init(info, env, plan)
        status = collect_status(info, env)
        left = _left_to_do(status)
        if args.json:
            payload = {**result.to_dict(), "dry_run": False, "left": [item.to_dict() for item in left]}
            payload["protection"] = status.protection
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(render_init(result, dry_run=False, left=left, status=status))
        return 0

    return _run("init", body)


def cmd_status(args: argparse.Namespace) -> int:
    def body() -> int:
        env = dict(os.environ)
        info = resolve_repo(Path(args.repo) if args.repo else Path.cwd())
        status = collect_status(info, env)
        print(json.dumps(status.to_dict(), indent=2, sort_keys=True) if args.json else render_status(status))
        return 0

    return _run("status", body)
