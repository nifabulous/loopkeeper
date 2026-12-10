"""Review memory: the findings earlier reviews of a change left open (spec step 4b, PRD FR-05).

``local-review`` sends the model the findings the arbiter will still hold open, so
the model can report each as OPEN or RESOLVED instead of dropping it, which the
arbiter reads as an accounting gap. The set is exactly the arbiter's: the reviews
of the change are selected as ``local-history`` selects them, as if the review
about to run were already the newest, and replayed with ``arbiter.replay_findings``.
Findings of other branches, and of reviews rewritten away or already part of the
base, are never included.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from ..arbiter import replay_findings
from ..errors import ConfigError
from ..prompt import MAX_FINDING_NOTE_BYTES, PreviousFinding
from ..schema import _is_sanitized_diff_file, parse_history
from ..untrusted import defang
from .history import branch_runs, build_rounds, select_history, validate_history
from .runs import list_run_entries, runs_root

# The model's own words (a verification note) are bounded so one finding stays one short line:
# at most this many bytes as written, that is as ASCII-escaped JSON.
MAX_NOTE_BYTES = MAX_FINDING_NOTE_BYTES


def _latest_note(rounds: Sequence[Mapping[str, object]], finding_id: str) -> str:
    """The note of *finding_id*'s newest entry that has one: its verification text, else its unverifiable reason.

    A ``NEW`` entry starts a new incarnation of the id, so a note about an earlier, resolved one is dropped.
    """
    note = ""
    for round_ in rounds:
        trailer = round_.get("trailer")
        if not isinstance(trailer, Mapping):
            continue
        for finding in trailer.get("findings", []):
            if finding.get("id") != finding_id:
                continue
            if finding.get("state") == "NEW":
                note = ""
            evidence = finding.get("evidence")
            unverifiable = finding.get("unverifiable")
            if isinstance(evidence, Mapping) and evidence.get("verification"):
                note = str(evidence["verification"])
            elif isinstance(unverifiable, Mapping) and unverifiable.get("missing"):
                note = str(unverifiable["missing"])
    note = note.encode("utf-8", errors="replace").decode("utf-8")  # a lone surrogate cannot be cut or written
    note = defang(" ".join(note.split()))  # before the JSON: defanging a finished line could eat its end
    note = note[:MAX_NOTE_BYTES]
    while len(json.dumps(note)) - 2 > MAX_NOTE_BYTES:  # a character outside ASCII is written as up to 12 bytes
        note = note[:-1]
    return note.strip()


def open_findings_for(
    root: Path,
    state: Path,
    repo_id: str,
    repo_slug: str,
    *,
    branch: str,
    head_sha: str,
    base_ref: str,
    trusted_revision: str,
    changed_files: Sequence[str],
) -> tuple[PreviousFinding, ...]:
    """The open findings of the change's earlier reviews, as lines for the prompt, oldest finding first.

    *head_sha*, *base_ref*, *trusted_revision* and *changed_files* describe the review
    about to run. A corrupt run record of the repository (the runs of every branch are read) raises
    ``ConfigError`` naming its ``run.json``, as it does for ``local-history``. Rounds the history
    schema rejects give no findings: the branch stays reviewable, though it cannot be arbitrated.
    """
    runs = branch_runs(state, repo_id, list_run_entries(state, repo_id), branch)
    pending: dict[str, object] = {
        "run_id": "pending",
        "head_sha": head_sha,
        "base_ref": base_ref,
        "trusted_revision": trusted_revision,
    }
    kept, _segment, _reason = select_history(root, [*runs, pending], head_sha)
    earlier = [record for record in kept if record is not pending]
    if not earlier:
        return ()
    sequence = {str(record["run_id"]): index + 1 for index, record in enumerate(runs)}
    rounds = build_rounds(state, repo_id, earlier, sequence, another_follows=True)
    history = {
        "schema": 1,
        "repo": repo_slug,
        "pr": 1,
        "current_head_sha": head_sha,
        "current_diff_files": [name for name in changed_files if _is_sanitized_diff_file(name)],
        "rounds": rounds,
    }
    newest_run = runs_root(state, repo_id) / str(earlier[-1]["run_id"]) / "run.json"
    try:
        validate_history(history, newest_run)
    except ConfigError:
        # The schema rejects these rounds for good (for example a finding listed as RESOLVED twice), so
        # no review of this branch can be arbitrated; refusing to review would only lock the branch out.
        return ()
    replay = replay_findings(parse_history(json.loads(json.dumps(history))))
    tracked = sorted(replay["open_findings"], key=lambda t: (t.first_round, t.id))
    lines: list[PreviousFinding] = []
    for finding in tracked:
        item: dict[str, object] = {"id": finding.id, "sev": finding.sev, "file": finding.file, "cat": finding.cat}
        note = _latest_note(rounds, finding.id)
        if note:
            item["note"] = note
        lines.append(
            # ASCII only: a model-written file name may hold U+2028 or a lone surrogate, which would
            # split the line when it is read back or fail to encode.
            PreviousFinding(finding.id, json.dumps(item, sort_keys=True, separators=(",", ":")))
        )
    return tuple(lines)
