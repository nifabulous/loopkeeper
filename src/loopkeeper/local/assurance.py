"""Shared read-only assurance summaries for CLI and future dashboard clients."""

from __future__ import annotations

import os
from dataclasses import dataclass
from collections.abc import Sequence
from pathlib import Path
from typing import Mapping

from ..errors import ConfigError
from ..schema import parse_trailer
from .config_identity import current_fingerprint
from .dispositions import load_dispositions
from .history import arbitrate, build_local_history, default_branch, resolve_selected_head
from .registry import resolve_repo
from .runs import list_run_entries
from .sessions import list_sessions
from .setup import collect_status
from .paths import check_regular_file

MAX_ASSURANCE_REVIEW_BYTES = 1_000_000


@dataclass(frozen=True)
class AssuranceSummary:
    repo: str
    repo_id: str
    branch: str
    head_sha: str
    base_ref: str | None
    base_sha: str | None
    trusted_revision: str | None
    config_fingerprint: str | None
    freshness: str
    coverage: Mapping[str, object]
    findings: tuple[Mapping[str, object], ...]
    dispositions: tuple[Mapping[str, object], ...]
    intent: Mapping[str, object]
    test_evidence: tuple[Mapping[str, object], ...]
    arbiter: Mapping[str, object] | None
    gate: Mapping[str, object]
    session: Mapping[str, object] | None
    next_action: str

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.repo,
            "repo_id": self.repo_id,
            "branch": self.branch,
            "head_sha": self.head_sha,
            "base_ref": self.base_ref,
            "base_sha": self.base_sha,
            "trusted_revision": self.trusted_revision,
            "config_fingerprint": self.config_fingerprint,
            "freshness": self.freshness,
            "coverage": dict(self.coverage),
            "findings": list(self.findings),
            "dispositions": list(self.dispositions),
            "intent": dict(self.intent),
            "test_evidence": list(self.test_evidence),
            "arbiter": dict(self.arbiter) if self.arbiter is not None else None,
            "gate": dict(self.gate),
            "session": dict(self.session) if self.session is not None else None,
            "next_action": self.next_action,
        }


def _finding_dict(finding) -> dict[str, object]:
    value: dict[str, object] = {
        "id": finding.id,
        "sev": finding.sev,
        "state": finding.state,
        "file": finding.file,
        "cat": finding.cat,
    }
    if finding.evidence is not None:
        value["evidence"] = {
            "files": list(finding.evidence.files),
            "verification": finding.evidence.verification,
        }
    if finding.unverifiable is not None:
        value["unverifiable"] = dict(finding.unverifiable)
    return value


def _run_findings(run_dir: Path) -> tuple[tuple[Mapping[str, object], ...], Mapping[str, str]]:
    review_path = run_dir / "review.md"
    if not review_path.exists() and not review_path.is_symlink():
        return (), {"status": "missing", "reason": "review output is missing"}
    try:
        check_regular_file(review_path, "review output")
        with review_path.open("rb") as handle:
            raw = handle.read(MAX_ASSURANCE_REVIEW_BYTES + 1)
    except (ConfigError, OSError) as exc:
        return (), {"status": "unavailable", "reason": str(exc)[:512]}
    if len(raw) > MAX_ASSURANCE_REVIEW_BYTES:
        return (), {"status": "unavailable", "reason": "review output exceeds the assurance read limit"}
    try:
        review = raw.decode("utf-8")
    except UnicodeDecodeError:
        return (), {"status": "unavailable", "reason": "review output is not UTF-8"}
    validation = parse_trailer(review)
    if not validation.valid or validation.trailer is None:
        return (), {"status": "invalid", "reason": validation.diagnostic or "review has no valid trailer"}
    return tuple(_finding_dict(item) for item in validation.trailer.findings), {"status": "complete", "reason": ""}


def _freshness(record: Mapping[str, object], head_sha: str, env: Mapping[str, str], root: Path) -> str:
    if record.get("valid") is not True:
        return "invalid"
    if record.get("head_sha") != head_sha:
        return "stale-head"
    config = record.get("config")
    current = current_fingerprint(env, root)
    if current is not None and isinstance(config, Mapping) and config.get("fingerprint") != current:
        return "stale-config"
    return "current"


def _next_action(freshness: str, record: Mapping[str, object] | None, arbiter: Mapping[str, object] | None) -> str:
    if record is None or freshness == "missing":
        return "run a committed local review"
    if freshness == "invalid":
        return "inspect the failed review and run a fresh review"
    if freshness == "stale-head":
        return "review the current branch tip"
    if freshness == "stale-config":
        return "run a review with the current configuration"
    counts = record.get("counts") if isinstance(record.get("counts"), Mapping) else {}
    if counts.get("p1", 0):
        return "resolve the open P1 findings and run a fresh review"
    if counts.get("p2", 0):
        return "review the P2 findings before pushing"
    if arbiter is None:
        return "build local history before relying on the arbiter"
    if arbiter.get("needs_human"):
        return "human review is required before pushing"
    if arbiter.get("recommendation") in {"MERGE-CLEAN", "MERGE-WITH-GAPS"}:
        return "human decides whether to push or merge"
    return "continue the review loop"


def build_assurance_summary(
    root: Path,
    state: Path,
    *,
    branch: str | None = None,
    env: Mapping[str, str] | None = None,
    entries: Sequence[tuple[Path, Mapping[str, object]]] | None = None,
) -> AssuranceSummary:
    info = resolve_repo(root)
    current_env = dict(os.environ) if env is None else dict(env)
    selected_branch = branch or default_branch(info.root)
    head_sha = resolve_selected_head(info.root, selected_branch, None)
    status = collect_status(info, current_env)
    source_entries = list_run_entries(state, info.repo_id) if entries is None else entries
    branch_entries = [(path, record) for path, record in source_entries if record.get("branch") == selected_branch]
    latest = branch_entries[-1] if branch_entries else None
    record = latest[1] if latest else None
    run_dir = latest[0] if latest else None
    freshness = _freshness(record, head_sha, current_env, info.root) if record else "missing"

    local = None
    arbiter = None
    if record is not None:
        try:
            local = build_local_history(
                info.root,
                state,
                info.repo_id,
                info.slug,
                branch=selected_branch,
                selected_head=head_sha,
                entries=source_entries,
            )
            arbiter = arbitrate(local)
        except ConfigError:
            arbiter = None

    if run_dir is not None:
        findings, review_artifact = _run_findings(run_dir)
    else:
        findings, review_artifact = (), {"status": "missing", "reason": "no review run"}
    dispositions = tuple(item.to_dict() for item in load_dispositions(state, info.repo_id))
    config = record.get("config") if isinstance(record, Mapping) else None
    intent = {}
    config_fingerprint = None
    if isinstance(config, Mapping):
        config_fingerprint = config.get("fingerprint") if isinstance(config.get("fingerprint"), str) else None
        if config.get("intent_sha256"):
            intent = {"present": True, "sha256": config["intent_sha256"]}
        else:
            intent = {"present": False}

    sessions = [item for item in list_sessions(state, info.repo_id) if item.branch == selected_branch and item.head_sha == head_sha]
    active = next((item for item in reversed(sessions) if item.state in {"running", "paused", "needs-human"}), None)
    session = active.to_dict() if active else None
    counts = record.get("counts") if isinstance(record, Mapping) and isinstance(record.get("counts"), Mapping) else {}
    coverage = {
        "changed_files": len(record.get("changed_files", [])) if isinstance(record, Mapping) and isinstance(record.get("changed_files"), list) else 0,
        "diff_truncated": record.get("diff_truncated") is True if record else False,
        "prompt_complete": record.get("diff_truncated") is not True if record else False,
        "review_artifact": review_artifact,
    }
    gate = {
        "status": record.get("status") if record else "missing",
        "valid": record.get("valid") is True if record else False,
        "exit_code": record.get("exit_code") if record else None,
        "counts": dict(counts),
        "protection": status.protection,
    }
    return AssuranceSummary(
        repo=info.slug,
        repo_id=info.repo_id,
        branch=selected_branch,
        head_sha=head_sha,
        base_ref=str(record["base_ref"]) if record and record.get("base_ref") else status.base_ref,
        base_sha=str(record["base_sha"]) if record and record.get("base_sha") else None,
        trusted_revision=str(record["trusted_revision"]) if record and record.get("trusted_revision") else status.trusted_revision,
        config_fingerprint=config_fingerprint,
        freshness=freshness,
        coverage=coverage,
        findings=findings,
        dispositions=dispositions,
        intent=intent,
        test_evidence=(),
        arbiter=arbiter,
        gate=gate,
        session=session,
        next_action=_next_action(freshness, record, arbiter),
    )
