"""`loopkeeper local-arbitrate`: the existing arbiter's decision on the local history (spec 5.8, 5.9d)."""

from __future__ import annotations

import json
from pathlib import Path

from loopkeeper.cli import main
from loopkeeper.local.registry import resolve_repo
from loopkeeper.local.runs import list_runs, runs_root

from .conftest import CLEAN_REVIEW, P1_REVIEW, P2_REVIEW, git

RESOLVED_P1_REVIEW = (
    "Fixed.\n\n"
    '<!-- loopkeeper-verdict: {"schema":2,"verdict":"CLEAN","findings":['
    '{"sev":"P1","state":"RESOLVED","file":"app.py","cat":"security","id":"unsafe-print",'
    '"evidence":{"files":["app.py"],"verification":"print no longer echoes input"}}]} -->'
)


def _review(repo: Path, fake_model, text: str, *extra: str) -> None:
    fake_model.text = text
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main", *extra]) == 0


def _commit(repo: Path, content: str) -> None:
    (repo / "app.py").write_text(content, encoding="utf-8")
    git(repo, "commit", "-qam", "edit")


def _arbitrate(repo: Path, capsys, *extra: str) -> dict:
    capsys.readouterr()
    assert main(["local-arbitrate", "--repo", str(repo), "--json", *extra]) == 0
    return json.loads(capsys.readouterr().out)


def _arbitrate_file(repo: Path, tmp_path: Path, capsys) -> dict:
    """The decision `loopkeeper arbitrate` reaches on the same history, for comparison."""
    capsys.readouterr()
    assert main(["local-history", "--repo", str(repo)]) == 0
    history_path = tmp_path / "history.json"
    history_path.write_text(capsys.readouterr().out, encoding="utf-8")
    out = tmp_path / "arbitrate-out"
    assert main(["arbitrate", "--history", str(history_path), "--output-dir", str(out)]) == 0
    return json.loads((out / "decision.json").read_text(encoding="utf-8"))


def _same_decision(local: dict, reference: dict) -> None:
    for key in ("recommendation", "loop_action", "cited_rule", "needs_human", "round_count"):
        assert local[key] == reference[key], key


def test_clean_review_matches_the_existing_arbiter(repo, model_env, fake_model, tmp_path, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    result = _arbitrate(repo, capsys)
    assert result["decision"]["recommendation"] == "MERGE-CLEAN" and result["reason"] is None
    _same_decision(result["decision"], _arbitrate_file(repo, tmp_path, capsys))


def test_open_p1_continues(repo, model_env, fake_model, tmp_path, capsys):
    _review(repo, fake_model, P1_REVIEW)
    decision = _arbitrate(repo, capsys)["decision"]
    assert (decision["recommendation"], decision["loop_action"]) == ("CONTINUE", "CONTINUE")
    _same_decision(decision, _arbitrate_file(repo, tmp_path, capsys))


def test_p1_resolved_with_evidence_waits_for_a_human(repo, model_env, fake_model, tmp_path, capsys):
    _review(repo, fake_model, P1_REVIEW)
    _commit(repo, "print('fixed')\n")
    _review(repo, fake_model, RESOLVED_P1_REVIEW)
    decision = _arbitrate(repo, capsys)["decision"]
    assert (decision["recommendation"], decision["cited_rule"], decision["round_count"]) == (
        "NEEDS-HUMAN",
        "P1-RESOLUTION-PENDING",
        2,
    )
    _same_decision(decision, _arbitrate_file(repo, tmp_path, capsys))


def test_p2_only_history_follows_the_arbiter(repo, model_env, fake_model, tmp_path, capsys):
    _review(repo, fake_model, P2_REVIEW)
    _same_decision(_arbitrate(repo, capsys)["decision"], _arbitrate_file(repo, tmp_path, capsys))


def test_invalid_latest_round_never_merges(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    _commit(repo, "print('v3')\n")
    _review(repo, fake_model, CLEAN_REVIEW + "\ntrailing text")
    assert not _arbitrate(repo, capsys)["decision"]["recommendation"].startswith("MERGE")


def test_truncated_latest_review_never_merges(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW, "--max-diff-bytes", "10")
    assert not _arbitrate(repo, capsys)["decision"]["recommendation"].startswith("MERGE")


def test_no_reviews_in_the_segment_gives_no_decision(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, P1_REVIEW)
    git(repo, "commit", "-q", "--amend", "-m", "rewritten")
    result = _arbitrate(repo, capsys)
    assert (result["decision"], result["reason"]) == (None, "no-reviews")
    assert result["segment"]["reason"] == "not-ancestor"


def test_older_commit_reviewed_last_gives_no_decision(repo, model_env, fake_model, capsys):
    first = git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "print('v3')\n")
    _review(repo, fake_model, P1_REVIEW)
    git(repo, "checkout", "-q", first)
    _review(repo, fake_model, CLEAN_REVIEW, "--head", first, "--branch", "feature")
    git(repo, "checkout", "-q", "feature")
    result = _arbitrate(repo, capsys)
    assert (result["decision"], result["reason"]) == (None, "older-commit-reviewed-last")


def test_corrupt_record_exits_2_with_its_path(repo, model_env, fake_model, isolated_env, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    state = isolated_env / ".local" / "state" / "loopkeeper"
    info = resolve_repo(repo)
    run_json = runs_root(state, info.repo_id) / list_runs(state, info.repo_id)[0]["run_id"] / "run.json"
    run_json.write_text("{broken", encoding="utf-8")
    assert main(["local-arbitrate", "--repo", str(repo)]) == 2
    err = capsys.readouterr().err
    assert "run record is corrupt" in err and str(run_json) in err


def test_result_carries_segment_head_and_pr(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    _commit(repo, "print('later')\n")
    result = _arbitrate(repo, capsys, "--pr", "7")
    assert (result["pr"], result["pr_synthetic"], result["head_reviewed"]) == (7, False, False)
    assert result["branch"] == "feature" and result["repo"] == "local/repo"
    assert set(result["segment"]) == {"start_run_id", "start_head_sha", "excluded_runs", "skipped_later_runs", "reason"}
    assert "history" not in result and "no_decision_reason" not in result


def test_plain_output_names_the_recommendation_and_caveats(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    git(repo, "commit", "-q", "--amend", "-m", "rewritten")
    _review(repo, fake_model, CLEAN_REVIEW)
    _commit(repo, "print('later')\n")
    capsys.readouterr()
    assert main(["local-arbitrate", "--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "feature at" in out and "MERGE-CLEAN (CLEAN), 1 round(s)" in out
    assert "newer commits on the branch are not reviewed yet" in out
    assert "1 earlier review(s) left out: rewritten away or no longer in this branch" in out
    assert "local decision (no hosted PR number given)" in out


def test_plain_output_shows_needs_human_not_continue(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW + "\ntrailing text")
    capsys.readouterr()
    assert main(["local-arbitrate", "--repo", str(repo)]) == 0
    assert "NEEDS-HUMAN" in capsys.readouterr().out


def test_plain_output_for_skipped_later_reviews(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    first = git(repo, "rev-parse", "HEAD").strip()
    _commit(repo, "print('v3')\n")
    _review(repo, fake_model, P1_REVIEW)
    capsys.readouterr()
    assert main(["local-arbitrate", "--repo", str(repo), "--head", first]) == 0
    assert "1 review(s) of commits after the selected head are not included" in capsys.readouterr().out


def test_plain_output_for_no_reviews(repo, capsys):
    assert main(["local-arbitrate", "--repo", str(repo)]) == 0
    assert "no decision: no committed reviews in the current segment (reason: no-reviews)" in capsys.readouterr().out


def test_plain_output_names_the_decided_commit_and_base(repo, model_env, fake_model, capsys):
    reviewed = git(repo, "rev-parse", "HEAD").strip()
    _review(repo, fake_model, CLEAN_REVIEW)
    capsys.readouterr()
    assert main(["local-arbitrate", "--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    assert f"decided for {reviewed[:7]} against main" in out


def test_failure_after_the_reply_as_latest_round_needs_a_human(repo, model_env, fake_model, monkeypatch, capsys):
    import loopkeeper.artifacts as artifacts

    _review(repo, fake_model, CLEAN_REVIEW)
    _commit(repo, "print('v3')\n")
    fake_model.text = P1_REVIEW
    with monkeypatch.context() as patch:
        patch.setattr(artifacts, "write_artifacts", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
        assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) != 0
    assert _arbitrate(repo, capsys)["decision"]["recommendation"] == "NEEDS-HUMAN"


# --- reviews are never hidden while their commit is still in the change ---------


def _decision(result: dict) -> tuple[str, str]:
    return result["decision"]["recommendation"], result["decision"]["cited_rule"]


def test_reset_detour_keeps_the_p1_of_a_commit_the_branch_still_contains(repo, model_env, fake_model, capsys):
    first = git(repo, "rev-parse", "HEAD").strip()
    _review(repo, fake_model, P1_REVIEW)
    _commit(repo, "print('a detour')\n")
    _review(repo, fake_model, CLEAN_REVIEW)
    git(repo, "reset", "-q", "--hard", first)
    _commit(repo, "print('after the detour')\n")
    _review(repo, fake_model, CLEAN_REVIEW)
    assert _decision(_arbitrate(repo, capsys)) == ("NEEDS-HUMAN", "ACCOUNTING-GAP")


def test_re_reviewing_the_same_commit_after_a_detour_keeps_its_p1(repo, model_env, fake_model, capsys):
    first = git(repo, "rev-parse", "HEAD").strip()
    _review(repo, fake_model, P1_REVIEW)
    _commit(repo, "print('a detour')\n")
    _review(repo, fake_model, CLEAN_REVIEW)
    git(repo, "reset", "-q", "--hard", first)
    _review(repo, fake_model, CLEAN_REVIEW)
    assert _decision(_arbitrate(repo, capsys)) == ("NEEDS-HUMAN", "ACCOUNTING-GAP")


def _side_commit(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "side", "main")
    (repo / "side.txt").write_text("side line\n", encoding="utf-8")
    git(repo, "add", "side.txt")
    git(repo, "commit", "-qm", "side")


def test_reviewing_a_merge_keeps_the_p1_of_a_merged_in_commit(repo, model_env, fake_model, capsys):
    _side_commit(repo)
    _review(repo, fake_model, P1_REVIEW, "--branch", "feature")  # reviewed under the feature label
    git(repo, "checkout", "-q", "feature")
    _commit(repo, "print('feature work')\n")
    _review(repo, fake_model, CLEAN_REVIEW)
    git(repo, "merge", "-q", "--no-edit", "side")
    _review(repo, fake_model, CLEAN_REVIEW)
    assert _decision(_arbitrate(repo, capsys)) == ("NEEDS-HUMAN", "ACCOUNTING-GAP")


def test_reviewing_a_merge_keeps_the_branchs_own_p1(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, P1_REVIEW)
    _side_commit(repo)
    _review(repo, fake_model, CLEAN_REVIEW, "--branch", "feature")
    git(repo, "checkout", "-q", "feature")
    git(repo, "merge", "-q", "--no-edit", "side")
    _review(repo, fake_model, CLEAN_REVIEW)
    assert _decision(_arbitrate(repo, capsys)) == ("NEEDS-HUMAN", "ACCOUNTING-GAP")


def test_a_different_base_decides_against_that_base_and_says_which_reviews_left_out(
    repo, model_env, fake_model, capsys
):
    first = git(repo, "rev-parse", "HEAD").strip()
    _review(repo, fake_model, P1_REVIEW)
    git(repo, "branch", "stack", first)
    _commit(repo, "print('stacked on top')\n")
    _review(repo, fake_model, CLEAN_REVIEW, "--base", "stack")
    result = _arbitrate(repo, capsys)
    assert result["decision"]["recommendation"] == "MERGE-CLEAN"
    assert (result["base_ref"], result["segment"]["reason"], result["segment"]["excluded_runs"]) == ("stack", "in-base", 1)
    capsys.readouterr()
    assert main(["local-arbitrate", "--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "against stack" in out and "1 earlier review(s) left out: of commits already part of the base" in out


def _truncated_p1_then_clean(repo: Path, fake_model) -> None:
    _review(repo, fake_model, P1_REVIEW, "--max-diff-bytes", "10")  # the model saw part of the diff
    _commit(repo, "print('after the truncated review')\n")
    _review(repo, fake_model, CLEAN_REVIEW)


def test_truncated_review_that_found_a_p1_keeps_it(repo, model_env, fake_model, capsys):
    _truncated_p1_then_clean(repo, fake_model)
    assert _decision(_arbitrate(repo, capsys)) == ("NEEDS-HUMAN", "ACCOUNTING-GAP")


def test_truncated_newest_review_needs_a_human(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW, "--max-diff-bytes", "10")
    assert _arbitrate(repo, capsys)["decision"]["recommendation"] == "NEEDS-HUMAN"


def test_truncated_newest_review_with_findings_is_still_an_invalid_round(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, P2_REVIEW, "--max-diff-bytes", "10")  # the only review, and it saw part of the diff
    decision = _arbitrate(repo, capsys)["decision"]
    assert (decision["recommendation"], decision["cited_rule"]) == ("NEEDS-HUMAN", "MALFORMED-TRAILER")


def test_truncated_review_without_findings_does_not_block_a_later_clean_review(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW, "--max-diff-bytes", "10")
    _commit(repo, "print('after the truncated review')\n")
    _review(repo, fake_model, CLEAN_REVIEW)
    assert _arbitrate(repo, capsys)["decision"]["recommendation"] == "MERGE-CLEAN"


def test_many_reviews_of_one_commit_cost_a_fixed_number_of_git_calls(repo, model_env, fake_model, isolated_env, capsys, monkeypatch):
    import shutil

    from loopkeeper.local import history as history_mod

    _review(repo, fake_model, CLEAN_REVIEW)
    _commit(repo, "print('after the reviews')\n")  # the reviewed commit is now an ancestor of the head, not the head
    _review(repo, fake_model, CLEAN_REVIEW)
    state = isolated_env / ".local" / "state" / "loopkeeper"
    root = runs_root(state, resolve_repo(repo).repo_id)
    source = root / list_runs(state, resolve_repo(repo).repo_id)[0]["run_id"]
    for index in range(40):
        run_id = f"20000101T000000{index:06d}Z-{index:08x}"
        shutil.copytree(source, root / run_id)
        record = json.loads((root / run_id / "run.json").read_text(encoding="utf-8"))
        record["run_id"] = run_id
        (root / run_id / "run.json").write_text(json.dumps(record), encoding="utf-8")
    calls = []
    real = history_mod.run_git
    monkeypatch.setattr(history_mod, "run_git", lambda *a, **k: calls.append(a[1]) or real(*a, **k))
    assert _arbitrate(repo, capsys)["decision"]["recommendation"] == "MERGE-CLEAN"
    assert len(calls) <= 8, calls
