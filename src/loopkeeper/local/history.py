"""Arbiter history from local run records, and the arbiter run on it (spec 5.8 to 5.13).

Reads committed runs without a lock (spec 5.6b), keeps every review of a commit the
selected head contains and the base does not, and turns each run into a Schema 1
round. Every decision comes from the existing arbiter (``arbiter.decide``); this
module never issues one.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..errors import ConfigError, SchemaError, TrustError
from ..review_output import summarize_trailer
from ..schema import _is_sanitized_diff_file, parse_history, parse_trailer
from ..types import Trailer
from .git import run_git
from .paths import check_regular_file, reject_inside_work_tree, state_dir
from .registry import resolve_repo
from .review import check_branch_label
from .runs import MODES, RUN_ID_RE, STATUS_ERROR_AFTER_REPLY, list_run_entries, runs_root
from .workspace import check_revision

LOCAL_AUTHOR = "loopkeeper-local"
MAX_REVIEW_BYTES = 1_000_000
SEGMENT_REASONS = ("none", "not-ancestor", "in-base")
# Why a branch with reviews still gets no decision (spec 5.9d).
NO_DECISION_REASONS = (
    "no-reviews",
    "older-commit-reviewed-last",
    "reviewed-commit-outside-segment",
    "base-moved",
    "base-unavailable",
)

# Matched with ``fullmatch``: ``$`` would also accept a trailing newline.
_SHA_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# Every status a committed run is recorded with: a failure before the model answered, a failure
# after it, or the status of the review itself (``cli.run_review``). Anything else is a corrupt record.
_RUN_STATUSES = ("error", STATUS_ERROR_AFTER_REPLY, "complete", "UNVERIFIABLE", "MALFORMED-TRAILER")
_MAX_COMMIT_LIST_BYTES = 16_000_000


@dataclass(frozen=True)
class Segment:
    """Which reviews the history uses and why runs were left out (spec 5.9b).

    ``start_run_id`` and ``start_head_sha`` name the oldest kept review (``None`` when
    none were kept); ``excluded_runs`` counts reviews left out as rewritten away or
    part of the base.
    """

    start_run_id: str | None
    start_head_sha: str | None
    excluded_runs: int
    skipped_later_runs: int
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "start_run_id": self.start_run_id,
            "start_head_sha": self.start_head_sha,
            "excluded_runs": self.excluded_runs,
            "skipped_later_runs": self.skipped_later_runs,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LocalHistory:
    repo: str
    branch: str
    selected_head: str
    head_reviewed: bool
    pr: int
    pr_synthetic: bool
    segment: Segment
    no_decision_reason: str | None
    history: dict[str, object] | None
    decided_head: str | None = None
    base_ref: str | None = None
    trusted_revision: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.repo,
            "branch": self.branch,
            "selected_head": self.selected_head,
            "head_reviewed": self.head_reviewed,
            "decided_head": self.decided_head,
            "base_ref": self.base_ref,
            "trusted_revision": self.trusted_revision,
            "pr": self.pr,
            "pr_synthetic": self.pr_synthetic,
            "segment": self.segment.to_dict(),
            "no_decision_reason": self.no_decision_reason,
            "history": self.history,
        }


def _run_json(state: Path, repo_id: str, run_id: str) -> Path:
    return runs_root(state, repo_id) / run_id / "run.json"


def checked_runs(entries: Sequence[tuple[Path, Mapping[str, object]]]) -> list[Mapping[str, object]]:
    """Every run record, refusing malformed identity fields (spec 5.6c).

    A field that cannot be trusted is reported with its path rather than read as
    "not this branch" or "not committed", which would drop the run silently. A
    record's ``run_id`` must name its own directory, so its review is always read
    from the run that recorded it.
    """
    for run_dir, record in entries:
        path = run_dir / "run.json"
        run_id = record.get("run_id")
        if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
            raise ConfigError(f"run record is corrupt (bad run_id {run_id!r}): {path}")
        if run_id != run_dir.name:
            raise ConfigError(f"run record is corrupt (run_id {run_id} does not match its directory): {path}")
        if record.get("mode") not in MODES:
            raise ConfigError(f"run record is corrupt (mode {record.get('mode')!r}): {path}")
        if record.get("branch") is not None and not isinstance(record.get("branch"), str):
            raise ConfigError(f"run record is corrupt (branch is not text): {path}")
    return [record for _, record in entries]


def _timestamp_ok(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.strptime(value, _TIMESTAMP_FORMAT).strftime(_TIMESTAMP_FORMAT) == value
    except ValueError:
        return False


def _check_review_run(state: Path, repo_id: str, record: Mapping[str, object]) -> None:
    """The fields a committed review needs to become a round."""
    path = _run_json(state, repo_id, str(record["run_id"]))
    problems = []
    for key in ("head_sha", "trusted_revision"):
        if not isinstance(record.get(key), str) or not _SHA_RE.fullmatch(str(record.get(key))):
            problems.append(key)
    if not isinstance(record.get("base_ref"), str) or not record.get("base_ref"):
        problems.append("base_ref")
    for key in ("valid", "diff_truncated"):
        if not isinstance(record.get(key), bool):
            problems.append(key)
    if record.get("status") not in _RUN_STATUSES:
        problems.append("status")
    if not _timestamp_ok(record.get("finished_at")):
        problems.append("finished_at")
    counts = record.get("counts")
    if not isinstance(counts, Mapping) or not all(
        isinstance(counts.get(key), int) and not isinstance(counts.get(key), bool) for key in ("p1", "p2", "p3")
    ):
        problems.append("counts")
    changed = record.get("changed_files")
    if not isinstance(changed, list) or not all(isinstance(name, str) for name in changed):
        problems.append("changed_files")
    if problems:
        raise ConfigError(f"run record is corrupt (bad {', '.join(problems)}): {path}")


def branch_runs(
    state: Path, repo_id: str, entries: Sequence[tuple[Path, Mapping[str, object]]], branch: str
) -> list[Mapping[str, object]]:
    """The branch's completed committed reviews, oldest first (spec 5.9).

    Draft runs (``branch`` or ``staged`` mode) and runs that failed before the
    model answered (``status: "error"``) are not reviews of a commit and never
    become rounds. A run that failed after the reply (``error-after-reply``) is
    kept: it is recorded invalid and becomes an invalid round.
    """
    runs = [
        record
        for record in checked_runs(entries)
        if record.get("mode") == "committed" and record.get("branch") == branch
    ]
    # Read every run of the branch as a record before leaving any out: a run recorded
    # with a branch had finished staging, so its commit fields are set even when it
    # then failed, and a corrupt one must not pass as an absent failure.
    for record in runs:
        _check_review_run(state, repo_id, record)
    return [record for record in runs if record.get("status") != "error"]


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    return run_git(root, ["merge-base", "--is-ancestor", ancestor, descendant], allow_failure=True) is not None


def _commit_set(root: Path, revisions: list[str]) -> set[str]:
    """The commits ``git rev-list`` names for *revisions* (one git call)."""
    out = run_git(root, ["rev-list", *revisions], max_bytes=_MAX_COMMIT_LIST_BYTES)
    return set((out or "").split())


def _segment(kept: Sequence[Mapping[str, object]], total: int, skipped_later: int, reason: str) -> Segment:
    start = kept[0] if kept else None
    return Segment(
        start_run_id=str(start["run_id"]) if start else None,
        start_head_sha=str(start["head_sha"]) if start else None,
        excluded_runs=total - len(kept) - skipped_later,
        skipped_later_runs=skipped_later,
        reason=reason,
    )


def _merge_base(root: Path, record: Mapping[str, object], selected_head: str) -> str | None:
    """The merge base of the record's base branch and the selected head, or None when the base cannot be resolved.

    The base is resolved by the name the newest review used, so a base branch that
    was deleted or renamed gives no merge base rather than a guess.
    """
    base_ref = str(record["base_ref"])
    try:
        check_revision(base_ref, "base_ref")
    except ConfigError:
        return None
    base_sha = run_git(root, ["rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}"], allow_failure=True)
    if not base_sha or not base_sha.strip():
        return None
    merge_base = (run_git(root, ["merge-base", base_sha.strip(), selected_head], allow_failure=True) or "").strip()
    return merge_base or None


def select_history(
    root: Path,
    runs: Sequence[Mapping[str, object]],
    selected_head: str,
    *,
    branch_tip: str | None = None,
) -> tuple[list[Mapping[str, object]], Segment, str | None]:
    """The reviews the decision uses, oldest first, their description, and a no-decision reason (spec 5.9a).

    A review is kept when its commit is part of the change: reachable from the
    selected head and not from the merge base of the selected head and the base
    branch (``git rev-list SELECTED ^MERGE_BASE``). Everything else is left out
    for a reason that makes it safe:

    - a commit that is no longer in the selected history was rewritten away
      (amend, rebase, force-push, reset) or belonged to a reused branch name;
    - a commit already part of the base was reviewed before it landed there;
    - a commit after the selected head (``--head`` named an older commit) is a
      later change, counted separately.

    Merges, detours and base merges therefore never hide a review: a P1 that
    later reviews no longer report makes the arbiter ask a human. A no-decision
    reason is returned, with the kept reviews, when the reviews cannot be
    trusted to describe the selected head: the base moved under the newest
    review, or a kept review is of a commit the newest reviewed commit does not
    contain.
    """
    later: set[str] = set()
    if branch_tip is not None and branch_tip != selected_head:
        later = _commit_set(root, [branch_tip, f"^{selected_head}"])
    candidates = [record for record in runs if str(record["head_sha"]) not in later]
    skipped_later = len(runs) - len(candidates)

    ancestors: dict[str, bool] = {}

    def in_history(head: str) -> bool:
        if head not in ancestors:
            ancestors[head] = head == selected_head or _is_ancestor(root, head, selected_head)
        return ancestors[head]

    newest = next((record for record in reversed(candidates) if in_history(str(record["head_sha"]))), None)
    if newest is None:
        reason = "not-ancestor" if candidates else "none"
        return [], _segment([], len(runs), skipped_later, reason), "no-reviews"
    merge_base = _merge_base(root, newest, selected_head)
    if merge_base is None:
        return [], _segment([], len(runs), skipped_later, "none"), "base-unavailable"

    contained = _commit_set(root, [selected_head, f"^{merge_base}"])
    kept = [record for record in candidates if str(record["head_sha"]) in contained]
    rewritten = any(not in_history(str(record["head_sha"])) for record in candidates)
    reason = "not-ancestor" if rewritten else "in-base" if len(kept) < len(candidates) else "none"
    segment = _segment(kept, len(runs), skipped_later, reason)
    if newest.get("trusted_revision") != merge_base:
        # A base branch merged in after the last review, or a branch name reused after
        # the old branch was merged: the old rounds describe a different change.
        return kept, segment, "base-moved"
    if not kept:
        return kept, segment, "no-reviews"
    anchor = str(kept[-1]["head_sha"])
    if anchor != selected_head:
        behind = _commit_set(root, [selected_head, f"^{anchor}"])
        for record in kept:
            head = str(record["head_sha"])
            if head in behind:
                # The newest review is of an older commit than one reviewed before it, or
                # of a commit merged in from another line the newest review does not contain.
                return kept, segment, (
                    "older-commit-reviewed-last" if _is_ancestor(root, anchor, head) else "reviewed-commit-outside-segment"
                )
    return kept, segment, None


def trailer_dict(trailer: Trailer) -> dict[str, object]:
    """A parsed trailer in the dict form a Schema 1 round carries (as ``render_history`` writes it)."""
    findings: list[dict[str, object]] = []
    for finding in trailer.findings:
        item: dict[str, object] = {
            "sev": finding.sev,
            "state": finding.state,
            "file": finding.file,
            "cat": finding.cat,
            "id": finding.id,
        }
        if finding.evidence is not None:
            item["evidence"] = {"files": list(finding.evidence.files), "verification": finding.evidence.verification}
        if finding.unverifiable is not None:
            item["unverifiable"] = dict(finding.unverifiable)
        findings.append(item)
    return {"schema": trailer.schema, "verdict": trailer.verdict, "findings": findings}


def _read_review(path: Path) -> str:
    check_regular_file(path, "review output")
    data = path.read_bytes()
    if len(data) > MAX_REVIEW_BYTES:
        raise ConfigError(f"review output is larger than {MAX_REVIEW_BYTES} bytes: {path}")
    return data.decode("utf-8", errors="replace")


def run_round(
    state: Path, repo_id: str, record: Mapping[str, object], sequence: int, created_at: str, *, latest: bool = True
) -> dict[str, object]:
    """One Schema 1 round for one committed run (spec 5.10).

    A run whose diff was truncated is an invalid round when it is the newest
    review: the model did not see the whole change (the pre-push gate refuses
    such runs for the same reason). An older truncated review that reported
    findings keeps them as a valid round, so a later review cannot silently drop
    a P1 the truncated one found; one that reported none stays invalid. A valid
    run always carries its trailer, so a valid round is never written without
    one: the arbiter would read a trailer-less valid round as "no findings". A
    run marked valid whose review has no valid trailer is a corrupt record and
    stops the history.
    """
    run_dir = runs_root(state, repo_id) / str(record["run_id"])
    head_sha = str(record["head_sha"])
    comment = {
        "comment_id": sequence,
        "created_at": created_at,
        "author_login": LOCAL_AUTHOR,
        "head_sha": head_sha,
        "marker": f"{LOCAL_AUTHOR}:{head_sha}",
        "body": "",
    }
    truncated = record.get("diff_truncated") is True
    if record.get("valid") is not True or (truncated and latest):
        return {"kind": "invalid", "comment": comment}
    review = _read_review(run_dir / "review.md")
    validation = parse_trailer(review)
    if not validation.valid or validation.trailer is None:
        raise ConfigError(f"run record says valid but its review has no valid trailer: {run_dir / 'review.md'}")
    summary = summarize_trailer(review)
    counts = summary["counts"]
    recorded = record.get("counts")
    assert isinstance(counts, dict) and isinstance(recorded, Mapping)
    if summary["verdict"] != record.get("verdict") or any(counts[key] != recorded.get(key) for key in ("p1", "p2", "p3")):
        raise ConfigError(f"run record's verdict or counts do not match its review: {run_dir / 'run.json'}")
    if truncated and not validation.trailer.findings:
        return {"kind": "invalid", "comment": comment}
    return {"kind": "valid", "comment": comment, "trailer": trailer_dict(validation.trailer)}


def build_rounds(
    state: Path,
    repo_id: str,
    kept: Sequence[Mapping[str, object]],
    sequence: Mapping[str, int],
    *,
    another_follows: bool = False,
) -> list:
    """Rounds in run order. ``created_at`` never goes backwards, so the arbiter's
    time sort keeps the newest run last even if the clock stepped back.

    With *another_follows* none of *kept* is the newest review: a review that has not
    run yet will be (review memory, ``memory.py``), so a truncated review among them
    counts as an older one."""
    rounds = []
    previous = ""
    for index, record in enumerate(kept):
        finished = str(record["finished_at"])
        created_at = finished if finished >= previous else previous
        previous = created_at
        latest = index == len(kept) - 1 and not another_follows
        rounds.append(run_round(state, repo_id, record, sequence[str(record["run_id"])], created_at, latest=latest))
    return rounds


def default_branch(root: Path) -> str:
    branch = (run_git(root, ["symbolic-ref", "--short", "-q", "HEAD"], allow_failure=True) or "").strip()
    if not branch:
        raise ConfigError("HEAD is detached; pass --branch")
    return branch


def _resolve_commit(root: Path, rev: str) -> str:
    sha = run_git(root, ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"], allow_failure=True)
    if not sha or not sha.strip():
        raise ConfigError(f"cannot resolve {rev!r} to a commit")
    return sha.strip()


def resolve_selected_head(root: Path, branch: str, head: str | None) -> str:
    """``--head`` if given, else the branch's current tip, as a full commit SHA (spec 5.8)."""
    return _resolve_commit(root, check_revision(head, "--head") if head is not None else f"refs/heads/{branch}")


def validate_history(history: dict[str, object], newest_run: Path) -> None:
    """Refuse a history ``loopkeeper arbitrate`` would refuse, naming the newest run."""
    try:
        parse_history(json.loads(json.dumps(history)))
    except SchemaError as exc:
        raise ConfigError(f"the rounds are rejected by the history schema ({exc}); newest run: {newest_run}") from None


def build_local_history(
    root: Path,
    state: Path,
    repo_id: str,
    repo_slug: str,
    *,
    branch: str,
    selected_head: str,
    pr: int | None = None,
    entries: Sequence[tuple[Path, Mapping[str, object]]] | None = None,
) -> LocalHistory:
    """The branch's reviews of the change as a Schema 1 history, plus segment and head information."""
    source_entries = list_run_entries(state, repo_id) if entries is None else entries
    runs = branch_runs(state, repo_id, source_entries, branch)
    sequence = {str(record["run_id"]): index + 1 for index, record in enumerate(runs)}
    tip = run_git(root, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"], allow_failure=True)
    kept, segment, no_decision = select_history(root, runs, selected_head, branch_tip=(tip or "").strip() or None)
    pr_number = pr if pr is not None else 1
    history: dict[str, object] | None = None
    head_reviewed = bool(kept) and kept[-1]["head_sha"] == selected_head
    if kept and no_decision is None:
        anchor = kept[-1]
        changed = anchor["changed_files"]
        assert isinstance(changed, list)
        history = {
            "schema": 1,
            "repo": repo_slug,
            "pr": pr_number,
            "current_head_sha": anchor["head_sha"],
            "current_diff_files": [name for name in changed if _is_sanitized_diff_file(name)],
            "rounds": build_rounds(state, repo_id, kept, sequence),
        }
        validate_history(history, _run_json(state, repo_id, str(anchor["run_id"])))
    return LocalHistory(
        repo=repo_slug,
        branch=branch,
        selected_head=selected_head,
        head_reviewed=head_reviewed,
        pr=pr_number,
        pr_synthetic=pr is None,
        segment=segment,
        no_decision_reason=no_decision,
        history=history,
        decided_head=str(kept[-1]["head_sha"]) if history is not None else None,
        base_ref=str(kept[-1]["base_ref"]) if history is not None else None,
        trusted_revision=str(kept[-1]["trusted_revision"]) if history is not None else None,
    )


def arbitrate(local: LocalHistory) -> dict[str, object] | None:
    """Run the existing arbiter on the history; None when there is no decision to make (spec 5.9d).

    The history goes through a JSON round trip and ``parse_history``, exactly as
    ``loopkeeper arbitrate --history`` reads a file.
    """
    if local.history is None:
        return None
    from ..arbiter import ArbiterConfig, decide

    decision = decide(parse_history(json.loads(json.dumps(local.history))), ArbiterConfig())
    return {
        "recommendation": decision.recommendation,
        "loop_action": decision.loop_action,
        "cited_rule": decision.cited_rule,
        "needs_human": decision.needs_human,
        "round_count": decision.round_count,
        "proposed_gaps": decision.proposed_gaps,
        "detail": decision.detail[:512] if decision.detail else "",
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


NO_DECISION_TEXT = {
    "no-reviews": "no reviews of commits in this change",
    "older-commit-reviewed-last": "the newest review is of an older commit than one reviewed before it; review the branch tip again",
    "reviewed-commit-outside-segment": "a commit merged into this branch was reviewed outside the current history; review the branch tip again",
    "base-moved": "the base branch has moved under this commit since the last review (merged in, or a reused branch name); review again",
    "base-unavailable": "the base branch the reviews used can no longer be resolved; fetch it or review again",
}


def add_history_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", default=None, help="path inside the repository (default: current directory)")
    parser.add_argument("--branch", default=None, help="branch whose runs to use (default: the checked-out branch)")
    parser.add_argument("--head", default=None, help="commit to decide for (default: the branch's current tip)")
    parser.add_argument("--pr", type=int, default=None, help="hosted PR number (default: 1, marked synthetic)")
    parser.add_argument("--json", action="store_true", help="print the full result as JSON")


def _local_history(args: argparse.Namespace) -> LocalHistory:
    if args.pr is not None and args.pr < 1:
        raise ConfigError("--pr must be a positive integer")
    info = resolve_repo(Path(args.repo) if args.repo else Path.cwd())
    state = reject_inside_work_tree(state_dir(os.environ), info.root, "state directory")
    branch = check_branch_label(info.root, args.branch) if args.branch is not None else default_branch(info.root)
    selected = resolve_selected_head(info.root, branch, args.head)
    return build_local_history(
        info.root,
        state,
        info.repo_id,
        info.slug,
        branch=branch,
        selected_head=selected,
        pr=args.pr,
    )


def _run(name: str, body) -> int:
    try:
        return body()
    except (ConfigError, TrustError, PermissionError) as exc:
        print(f"{name}: {exc}", file=sys.stderr)
        raise


def cmd_local_history(args: argparse.Namespace) -> int:
    """``loopkeeper local-history``: the Schema 1 history, or with ``--json`` the full result.

    The plain output is the history with a ``local`` key added (segment and head
    information); ``loopkeeper arbitrate --history`` ignores that key, so the file
    can be passed straight to it.
    """

    def body() -> int:
        local = _local_history(args)
        if args.json:
            print(json.dumps(local.to_dict(), indent=2, sort_keys=True))
        elif local.history is None:
            assert local.no_decision_reason is not None
            print(f"local-history: {local.branch}: {NO_DECISION_TEXT[local.no_decision_reason]}", file=sys.stderr)
        else:
            info = {key: value for key, value in local.to_dict().items() if key not in ("history", "repo", "pr")}
            print(json.dumps({**local.history, "local": info}, indent=2, sort_keys=True))
        return 0

    return _run("local-history", body)


def _caveats(local: LocalHistory) -> list[str]:
    notes = []
    if local.history is not None and not local.head_reviewed:
        notes.append("newer commits on the branch are not reviewed yet")
    if local.segment.excluded_runs:
        why = {
            "not-ancestor": "rewritten away or no longer in this branch",
            "in-base": "of commits already part of the base",
        }.get(local.segment.reason, local.segment.reason)
        notes.append(f"{local.segment.excluded_runs} earlier review(s) left out: {why}")
    if local.segment.skipped_later_runs:
        notes.append(f"{local.segment.skipped_later_runs} review(s) of commits after the selected head are not included")
    if local.pr_synthetic:
        notes.append("local decision (no hosted PR number given)")
    return notes


def cmd_local_arbitrate(args: argparse.Namespace) -> int:
    """``loopkeeper local-arbitrate``: the arbiter's decision on the local history. Exit 0 for every decision."""

    def body() -> int:
        local = _local_history(args)
        decision = arbitrate(local)
        result = {
            **{key: value for key, value in local.to_dict().items() if key not in ("history", "no_decision_reason")},
            "decision": decision,
            "reason": local.no_decision_reason if decision is None else None,
        }
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        short = local.selected_head[:7]
        if decision is None:
            assert local.no_decision_reason is not None
            reason = local.no_decision_reason
            print(f"{local.branch} at {short}: no decision: {NO_DECISION_TEXT[reason]} (reason: {reason})")
        else:
            assert local.decided_head is not None
            print(
                f"{local.branch} at {short}: {decision['recommendation']} ({decision['cited_rule']}), "
                f"{decision['round_count']} round(s), decided for {local.decided_head[:7]} "
                f"against {local.base_ref} (merge base {str(local.trusted_revision)[:7]})"
            )
        for note in _caveats(local):
            print(f"  {note}")
        return 0

    return _run("local-arbitrate", body)
