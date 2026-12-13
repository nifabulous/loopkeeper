"""``loopkeeper local-review``: review local changes without CI and record the run (spec section 6)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from ..attestation import AttestationVerifier
from ..errors import ConfigError, ManifestError, SecurityError, TransportError, TrustError
from ..exit_codes import EXIT_GATE, exit_code_for_exception
from ..review_output import summarize_trailer
from .config_identity import config_file_url_secrets, config_record, url_secrets
from .credentials import LocalSettings, resolve_local_settings
from .locks import require_posix_locking, review_lock
from .paths import config_file, default_trust_key_file, reject_inside_work_tree, state_dir
from .git import run_git
from .registry import RepoInfo, register, resolve_repo
from .intent import ChangeIntent, load_change_intent
from .sessions import append_round, load_session
from .runs import (
    MODES,
    RUN_SCHEMA,
    STATUS_ERROR_AFTER_REPLY,
    TRIGGERS,
    create_run_dir,
    redact_error,
    utc_now,
    write_run_record,
)
from .workspace import (
    DEFAULT_MAX_DIFF_BYTES,
    MAX_DIFF_BYTES_LIMIT,
    BaseRef,
    CollectedDiff,
    StagedWorkspace,
    load_trust_key,
    resolve_base,
    stage_workspace,
)

DEFAULT_LOCK_TIMEOUT = 600.0
_EXPECTED_ERRORS = (ConfigError, ManifestError, TrustError, SecurityError, TransportError, PermissionError)


def add_local_review_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", default=None, help="path inside the repository (default: current directory)")
    parser.add_argument("--remote", default=None, help="remote whose tracking branch is the push target")
    parser.add_argument("--base", default=None, help="base ref (default: origin/main, origin/master, main, master, as full ref names)")
    parser.add_argument("--head", default="HEAD", help="revision to review (default: HEAD)")
    parser.add_argument("--session", default=None, help="attach this bounded review session")
    parser.add_argument("--intent", default=None, help="optional advisory change-intent file inside the repository")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--staged", dest="mode", action="store_const", const="staged", help="review the index")
    mode.add_argument("--committed", dest="mode", action="store_const", const="committed", help="review commits only")
    parser.set_defaults(mode="branch")
    parser.add_argument("--model", default=None)
    parser.add_argument("--api-base-url", dest="api_base_url", default=None)
    parser.add_argument("--api-style", dest="api_style", default=None)
    parser.add_argument("--api-key-file", dest="api_key_file", default=None, help="file holding the API key (mode 600)")
    parser.add_argument("--max-output-tokens", dest="max_output_tokens", type=int, default=None)
    parser.add_argument("--max-output-bytes", dest="max_output_bytes", type=int, default=None)
    parser.add_argument("--request-timeout", dest="request_timeout", type=int, default=None)
    parser.add_argument("--reasoning-effort", dest="reasoning_effort", default=None)
    parser.add_argument("--max-diff-bytes", dest="max_diff_bytes", type=int, default=DEFAULT_MAX_DIFF_BYTES)
    gate = parser.add_mutually_exclusive_group()
    gate.add_argument("--fail-on-p1", dest="gate", action="store_const", const="p1", help="exit 5 on any P1")
    gate.add_argument("--fail-on-p2", dest="gate", action="store_const", const="p2", help="exit 5 on any P1 or P2")
    parser.set_defaults(gate=None)
    parser.add_argument("--trigger", choices=TRIGGERS, default="cli")
    parser.add_argument(
        "--branch",
        dest="branch_label",
        default=None,
        help="branch name to record for this run (default: the checked-out branch, else --head)",
    )
    parser.add_argument("--lock-timeout", dest="lock_timeout", type=float, default=DEFAULT_LOCK_TIMEOUT)
    parser.add_argument("--trust-key-file", dest="trust_key_file", default=None)
    parser.add_argument("--dry-run", dest="dry_run", action="store_true")
    parser.add_argument("--json", action="store_true")


def gate_failed(gate: str | None, counts: Mapping[str, int], *, valid: bool = True) -> bool:
    """True when an active gate blocks. A review without a valid trailer always blocks."""
    if gate is None:
        return False
    if not valid:
        return True
    if gate == "p1":
        return counts.get("p1", 0) > 0
    if gate == "p2":
        return counts.get("p1", 0) > 0 or counts.get("p2", 0) > 0
    return False


def _zero_counts() -> dict[str, int]:
    return {"p1": 0, "p2": 0, "p3": 0, "newOrOpen": 0, "resolved": 0}


def _flags(args: argparse.Namespace) -> dict[str, object]:
    return {
        "model": args.model,
        "api_base_url": args.api_base_url,
        "api_style": args.api_style,
        "api_key_file": args.api_key_file,
        "max_output_tokens": args.max_output_tokens,
        "max_output_bytes": args.max_output_bytes,
        "request_timeout": args.request_timeout,
        "reasoning_effort": args.reasoning_effort,
    }


def _stage(
    args: argparse.Namespace,
    info: RepoInfo,
    base: BaseRef,
    local: LocalSettings,
    work_dir: Path,
    key,
    open_findings=None,
    intent: ChangeIntent | None = None,
) -> StagedWorkspace:
    return stage_workspace(
        root=info.root,
        work_dir=work_dir,
        repo_slug=info.slug,
        base=base,
        head_ref=args.head,
        mode=args.mode,
        max_diff_bytes=args.max_diff_bytes,
        max_output_bytes=local.settings.max_output_bytes,
        key=key,
        open_findings=open_findings,
        intent=intent,
    )


def _open_findings_source(args: argparse.Namespace, info: RepoInfo, base: BaseRef, state: Path):
    """The review-memory callback for a committed review, or None for a draft (spec step 4b).

    Drafts are not rounds of the arbiter's history, so they get no memory; a committed review
    gets the findings earlier reviews of the change left open.
    """
    if args.mode != "committed":
        return None
    from .memory import open_findings_for

    def source(collected: CollectedDiff):
        return open_findings_for(
            info.root,
            state,
            info.repo_id,
            info.slug,
            branch=args.branch_label or collected.branch,
            head_sha=collected.head_sha,
            base_ref=base.ref,
            trusted_revision=collected.trusted_revision,
            changed_files=collected.changed_files,
        )

    return source


def _dry_run(
    args: argparse.Namespace,
    info: RepoInfo,
    base: BaseRef,
    key_path: Path,
    local: LocalSettings,
    state: Path,
    intent: ChangeIntent | None,
) -> int:
    from ..cli import review_prompt_coverage

    key = load_trust_key(key_path, create=False, repair_mode=False)
    with tempfile.TemporaryDirectory(prefix="loopkeeper-local-dry-") as tmp:
        staged = _stage(args, info, base, local, Path(tmp), key, _open_findings_source(args, info, base, state), intent)
        if key is not None:
            trust = staged.manifest["trust"]
            assert isinstance(trust, dict)
            AttestationVerifier().verify(trust["verification"]["record"], staged.manifest, key.path)
        collected = staged.collected
        coverage = review_prompt_coverage(staged.manifest, staged.trusted_root, staged.untrusted_root)
        result = {
            "dry_run": True,
            "repo": info.slug,
            "branch": args.branch_label or collected.branch,
            "base_ref": base.ref,
            "head_sha": collected.head_sha,
            "changed_files": list(collected.changed_files),
            "untracked_files": list(collected.untracked_files),
            "diff_bytes": len(collected.diff.encode("utf-8")),
            "diff_truncated": collected.diff_truncated or bool(coverage.cut(trusted=False)),
            "open_findings": staged.open_finding_count,
            "config_fingerprint": (
                config_record(
                    local.model,
                    local.settings,
                    intent_sha256=intent.sha256 if intent is not None else None,
                )["fingerprint"]
                if local.model
                else None
            ),
            "context_files": list(staged.context_files),
            "key_file": str(key_path),
            "key_status": "present" if key is not None else "would-create",
            "model": local.model,
            "api_key": "set" if local.api_key else "missing",
        }
    print(json.dumps(result, indent=2))
    return 0


def check_branch_label(root: Path, label: str) -> str:
    """Refuse a ``--branch`` label that is not a valid local branch name."""
    valid = run_git(root, ["check-ref-format", f"refs/heads/{label}"], allow_failure=True)
    if label.startswith("-") or valid is None:
        raise ConfigError(f"--branch {label!r} is not a valid branch name")
    return label


def _review(args: argparse.Namespace, env: Mapping[str, str], known_secrets: list[str | None]) -> int:
    from ..cli import ModelConfiguration, run_review

    if args.mode not in MODES:
        raise ConfigError(f"unknown mode {args.mode!r}")
    if not 0 < args.max_diff_bytes <= MAX_DIFF_BYTES_LIMIT:
        raise ConfigError(f"--max-diff-bytes must be an integer between 1 and {MAX_DIFF_BYTES_LIMIT}")
    if args.lock_timeout < 0:
        raise ConfigError("--lock-timeout must not be negative")

    info = resolve_repo(Path(args.repo) if args.repo else Path.cwd())
    if args.branch_label is not None:
        check_branch_label(info.root, args.branch_label)
    state = reject_inside_work_tree(state_dir(env), info.root, "state directory")
    if args.session is not None:
        session = load_session(state, info.repo_id, args.session)
        if session.state != "running":
            raise ConfigError(f"session {args.session} is not accepting reviews ({session.state})")
    key_path = reject_inside_work_tree(
        Path(args.trust_key_file) if args.trust_key_file else default_trust_key_file(env), info.root, "trust key file"
    )
    intent = load_change_intent(info.root, Path(args.intent) if args.intent else None)
    local = resolve_local_settings(_flags(args), env, config_file(env), info.root)
    known_secrets.append(local.api_key)  # every later error, stderr included, is redacted with it
    base = resolve_base(info.root, args.base, args.head, args.remote, allow_same_head=False)
    if args.dry_run:
        return _dry_run(args, info, base, key_path, local, state, intent)

    if local.model is None:
        raise ConfigError('no model bound: pass --model, set LOOPKEEPER_MODEL, or set "model" in the local config')
    if local.api_key is None:
        raise ConfigError(
            'no API key: pass --api-key-file, set LOOPKEEPER_API_KEY, or set "api_key_file" in the local config'
        )
    config = config_record(
        local.model,
        local.settings,
        intent_sha256=intent.sha256 if intent is not None else None,
    )  # before any run directory exists: a bad URL port fails here
    require_posix_locking()
    key = load_trust_key(key_path, create=True, repair_mode=True)
    assert key is not None
    model_config = ModelConfiguration(model=local.model, settings=local.settings, api_key=local.api_key)

    with review_lock(state, info.repo_id, args.lock_timeout):
        register(state, info)  # review lock first, then the short metadata write
        run_id, run_dir = create_run_dir(state, info.repo_id)
        record: dict[str, object] = {
            "schema": RUN_SCHEMA,
            "config": config,
            "run_id": run_id,
            "repo_id": info.repo_id,
            "slug": info.slug,
            "trigger": args.trigger,
            "mode": args.mode,
            "branch": None,
            "head_sha": None,
            "tree_sha": None,
            "base_ref": base.ref,
            "base_sha": base.sha,
            "trusted_revision": None,
            "changed_files": [],
            "diff_truncated": False,
            "status": "error",
            "valid": False,
            "verdict": "UNKNOWN",
            "counts": _zero_counts(),
            "usage": None,
            "cost_usd_micros": None,
            "started_at": utc_now(),
            "finished_at": None,
            "exit_code": None,
            "error": None,
        }
        try:
            with tempfile.TemporaryDirectory(prefix="loopkeeper-local-") as tmp:
                staged = _stage(
                    args,
                    info,
                    base,
                    local,
                    Path(tmp),
                    key,
                    _open_findings_source(args, info, base, state),
                    intent,
                )
                collected = staged.collected
                record.update(
                    branch=args.branch_label or collected.branch,
                    head_sha=collected.head_sha,
                    tree_sha=collected.tree_sha,
                    trusted_revision=collected.trusted_revision,
                    changed_files=list(collected.changed_files),
                    diff_truncated=collected.diff_truncated,
                )
                if args.session is not None:
                    load_session(state, info.repo_id, args.session)
                    if not isinstance(record["head_sha"], str) or not isinstance(record["branch"], str):
                        raise ConfigError("attached session review did not resolve a head and branch")
                run_review(
                    manifest_path=staged.manifest_path,
                    trusted_root=staged.trusted_root,
                    untrusted_root=staged.untrusted_root,
                    output_dir=run_dir,
                    key_file=key.path,
                    model_config=model_config,
                    # A failure from here on may have hidden a reply that found
                    # problems, so it is not recorded as a plain "error".
                    on_reply=lambda: record.update(status=STATUS_ERROR_AFTER_REPLY),
                    # The renderer says what it cut; a cut input means the review saw only part of it.
                    on_prompt=lambda coverage: record.update(
                        diff_truncated=bool(record["diff_truncated"]) or bool(coverage.cut(trusted=False))
                    ),
                    on_usage=lambda usage: record.update(
                        usage=dict(usage) if usage is not None else None,
                        cost_usd_micros=(local.pricing.estimate(usage) if usage is not None and local.pricing else None),
                    ),
                )
            review_md = (run_dir / "review.md").read_text(encoding="utf-8")
            trailer = json.loads((run_dir / "trailer.json").read_text(encoding="utf-8"))
        except Exception as exc:
            record.update(
                finished_at=utc_now(),
                exit_code=exit_code_for_exception(exc),
                error=_error_text(exc, [local.api_key, *url_secrets(local.settings.api_base_url)]),
            )
            write_run_record(run_dir, record)
            if args.session is not None and isinstance(record.get("head_sha"), str) and isinstance(record.get("branch"), str):
                append_round(
                    state,
                    info.repo_id,
                    args.session,
                    open_p1=False,
                    unverifiable=True,
                    expected_head_sha=record["head_sha"],
                    expected_branch=record["branch"],
                )
            raise

        summary = summarize_trailer(review_md)
        counts = summary["counts"]
        assert isinstance(counts, dict)
        valid = bool(trailer.get("valid")) and bool(summary["valid"])
        exit_code = EXIT_GATE if gate_failed(args.gate, counts, valid=valid) else 0
        if args.gate is not None and not valid:
            print("local-review: no valid verdict trailer in the review; the gate fails closed", file=sys.stderr)
        record.update(
            status=str(trailer.get("status", "unknown")),
            valid=valid,
            verdict=summary["verdict"],
            counts=counts,
            finished_at=utc_now(),
            exit_code=exit_code,
        )
        write_run_record(run_dir, record)
        if args.session is not None:
            append_round(
                state,
                info.repo_id,
                args.session,
                open_p1=counts.get("p1", 0) > 0,
                unverifiable=not valid or record["status"] in ("UNVERIFIABLE", "MALFORMED-TRAILER", STATUS_ERROR_AFTER_REPLY),
                expected_head_sha=record["head_sha"],
                expected_branch=record["branch"],
            )

    if args.json:
        print(json.dumps({"run": record, "run_dir": str(run_dir)}, indent=2, sort_keys=True))
    else:
        print(review_md)
        print(
            f"Run {run_id} recorded in {run_dir} (status: {record['status']}, "
            f"P1: {counts['p1']}, P2: {counts['p2']}, P3: {counts['p3']})"
        )
    return exit_code


def _error_text(exc: BaseException, secrets: Sequence[str | None]) -> str:
    """Message for an expected error (redacted); only the class name for anything else.

    An unexpected exception can quote request data in an escaped form that
    exact-match redaction cannot find, so its message is never stored.
    """
    if isinstance(exc, _EXPECTED_ERRORS):
        return redact_error(exc, secrets)
    return f"unexpected {exc.__class__.__name__}"


def cmd_local_review(args: argparse.Namespace) -> int:
    """Entry point from ``loopkeeper.cli``. Prints a one-line redacted reason before re-raising.

    ``known_secrets`` starts with the environment key and gains the resolved key
    once settings load, so an error from any stage never prints a credential.
    """
    env = dict(os.environ)
    known_secrets: list[str | None] = [
        env.get("LOOPKEEPER_API_KEY", "").strip() or None,
        *url_secrets(args.api_base_url or env.get("LOOPKEEPER_API_BASE_URL")),
        *config_file_url_secrets(env),
    ]
    try:
        return _review(args, env, known_secrets)
    except _EXPECTED_ERRORS as exc:
        print(f"local-review: {redact_error(exc, known_secrets)}", file=sys.stderr)
        raise
    except Exception as exc:
        print(f"local-review: {_error_text(exc, known_secrets)}", file=sys.stderr)
        raise
