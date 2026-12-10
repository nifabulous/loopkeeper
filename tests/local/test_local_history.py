"""`loopkeeper local-history`: rounds, segments and head information from local runs (spec 5.8 to 5.13)."""

from __future__ import annotations

import ast
import json
import time
from pathlib import Path

import pytest

from loopkeeper.cli import main
from loopkeeper.errors import TransportError
from loopkeeper.local import history as history_mod
from loopkeeper.local.locks import review_lock
from loopkeeper.local.registry import resolve_repo
from loopkeeper.local.runs import list_runs, runs_root

from .conftest import CLEAN_REVIEW, P1_REVIEW, P2_REVIEW, git

RESOLVED_TWICE_REVIEW = (
    "Fixed.\n\n"
    '<!-- loopkeeper-verdict: {"schema":2,"verdict":"CLEAN","findings":['
    '{"sev":"P2","state":"RESOLVED","file":"app.py","cat":"functional","id":"v2-print",'
    '"evidence":{"files":["app.py"],"verification":"print removed"}}]} -->'
)


def _state(home: Path) -> Path:
    return home / ".local" / "state" / "loopkeeper"


def _sha(repo: Path, rev: str = "HEAD") -> str:
    return git(repo, "rev-parse", rev).strip()


def _review(repo: Path, fake_model, text: str, *extra: str) -> None:
    fake_model.text = text
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main", *extra]) == 0


def _commit(repo: Path, name: str, content: str) -> str:
    (repo / name).write_text(content, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-qm", f"edit {name}")
    return _sha(repo)


def _history(repo: Path, capsys, *extra: str) -> dict:
    capsys.readouterr()
    assert main(["local-history", "--repo", str(repo), "--json", *extra]) == 0
    return json.loads(capsys.readouterr().out)


def _finding_ids(result: dict) -> list[str]:
    rounds = (result["history"] or {}).get("rounds", [])
    return [finding["id"] for r in rounds for finding in r.get("trailer", {}).get("findings", [])]


def _runs(repo: Path, home: Path) -> list[dict]:
    return list_runs(_state(home), resolve_repo(repo).repo_id)


def _run_dir(repo: Path, home: Path, index: int = -1) -> Path:
    return runs_root(_state(home), resolve_repo(repo).repo_id) / _runs(repo, home)[index]["run_id"]


def _edit_record(repo: Path, home: Path, index: int = -1, **changes) -> Path:
    path = _run_dir(repo, home, index) / "run.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record.update(changes)
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


# --- rounds (5.9, 5.10, 5.11, 5.12) -------------------------------------------


def test_one_committed_run_becomes_one_valid_round(repo, model_env, fake_model, isolated_env, capsys):
    _review(repo, fake_model, P2_REVIEW)
    [run] = _runs(repo, isolated_env)
    result = _history(repo, capsys)
    history = result["history"]
    assert (history["schema"], history["repo"], history["pr"]) == (1, "local/repo", 1)
    assert history["current_head_sha"] == _sha(repo) and history["current_diff_files"] == ["app.py"]
    [round_] = history["rounds"]
    assert set(round_) == {"kind", "comment", "trailer"}  # no "validation" key (5.10)
    assert round_["kind"] == "valid"
    assert round_["comment"] == {
        "comment_id": 1,
        "created_at": run["finished_at"],
        "author_login": "loopkeeper-local",
        "head_sha": _sha(repo),
        "marker": f"loopkeeper-local:{_sha(repo)}",
        "body": "",
    }
    assert round_["trailer"]["findings"] == [
        {"sev": "P2", "state": "NEW", "file": "app.py", "cat": "functional", "id": "v2-print"}
    ]
    assert (result["selected_head"], result["head_reviewed"]) == (_sha(repo), True)
    assert (result["pr"], result["pr_synthetic"], result["branch"]) == (1, True, "feature")
    assert result["no_decision_reason"] is None
    assert result["segment"] == {
        "start_run_id": run["run_id"],
        "start_head_sha": _sha(repo),
        "excluded_runs": 0,
        "skipped_later_runs": 0,
        "reason": "none",
    }


def test_pr_number_is_used_when_given(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    result = _history(repo, capsys, "--pr", "42")
    assert (result["history"]["pr"], result["pr_synthetic"]) == (42, False)


def test_drafts_errors_and_other_branches_are_not_rounds(repo, model_env, fake_model, capsys):
    fake_model.text = CLEAN_REVIEW
    assert main(["local-review", "--repo", str(repo)]) == 0  # branch mode: a draft
    fake_model.error = TransportError("connection refused")
    main(["local-review", "--repo", str(repo), "--committed", "--base", "main"])  # an error run
    fake_model.error = None
    _review(repo, fake_model, CLEAN_REVIEW, "--branch", "someone-else")
    result = _history(repo, capsys)
    assert result["history"] is None and result["no_decision_reason"] == "no-reviews"


@pytest.mark.parametrize(
    "changes, field",
    [({"head_sha": "not-a-sha"}, "head_sha"), ({"finished_at": None}, "finished_at"), ({"counts": "none"}, "counts")],
)
def test_a_corrupt_error_record_is_refused_not_ignored(
    repo, model_env, fake_model, isolated_env, capsys, changes, field
):
    # A run that failed before the model answered is left out, but only once its
    # record has been read as a well-formed record of this branch (spec 5.6c).
    fake_model.error = TransportError("connection refused")
    main(["local-review", "--repo", str(repo), "--committed", "--base", "main"])
    fake_model.error = None
    path = _edit_record(repo, isolated_env, **changes)
    assert main(["local-history", "--repo", str(repo)]) == 2
    err = capsys.readouterr().err
    assert "run record is corrupt" in err and field in err and str(path) in err


def test_invalid_committed_run_is_an_invalid_round_without_findings(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, P1_REVIEW + "\ntrailing text")
    [round_] = _history(repo, capsys)["history"]["rounds"]
    assert round_ == {"kind": "invalid", "comment": round_["comment"]}


def test_truncated_review_is_an_invalid_round(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW, "--max-diff-bytes", "10")
    [round_] = _history(repo, capsys)["history"]["rounds"]
    assert round_["kind"] == "invalid" and "trailer" not in round_


def test_older_truncated_review_keeps_its_findings_as_a_valid_round(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, P1_REVIEW, "--max-diff-bytes", "10")
    _commit(repo, "app.py", "print('v3')\n")
    _review(repo, fake_model, CLEAN_REVIEW)
    rounds = _history(repo, capsys)["history"]["rounds"]
    assert [r["kind"] for r in rounds] == ["valid", "valid"]
    assert _finding_ids(_history(repo, capsys)) == ["unsafe-print"]


def test_older_truncated_review_without_findings_stays_invalid(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW, "--max-diff-bytes", "10")
    _commit(repo, "app.py", "print('v3')\n")
    _review(repo, fake_model, CLEAN_REVIEW)
    rounds = _history(repo, capsys)["history"]["rounds"]
    assert [r["kind"] for r in rounds] == ["invalid", "valid"]


def test_comment_ids_follow_run_order_on_the_branch(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, P2_REVIEW)
    _commit(repo, "app.py", "print('v3')\n")
    _review(repo, fake_model, CLEAN_REVIEW)
    rounds = _history(repo, capsys)["history"]["rounds"]
    assert [r["comment"]["comment_id"] for r in rounds] == [1, 2]


def test_created_at_never_goes_backwards_when_the_clock_does(repo, model_env, fake_model, monkeypatch, capsys):
    times = iter(["2026-12-08T10:00:05Z"] * 3 + ["2026-12-08T10:00:01Z"] * 3)
    monkeypatch.setattr("loopkeeper.local.review.utc_now", lambda: next(times))
    _review(repo, fake_model, CLEAN_REVIEW)
    _review(repo, fake_model, CLEAN_REVIEW + "\ntrailing text")  # newest, but "finished" earlier
    rounds = _history(repo, capsys)["history"]["rounds"]
    assert [r["kind"] for r in rounds] == ["valid", "invalid"]
    assert rounds[1]["comment"]["created_at"] == "2026-12-08T10:00:05Z"


def test_new_commits_after_the_last_review_are_marked_unreviewed(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    reviewed = _sha(repo)
    _commit(repo, "app.py", "print('not reviewed')\n")
    result = _history(repo, capsys)
    assert result["head_reviewed"] is False and result["selected_head"] == _sha(repo)
    assert result["history"]["current_head_sha"] == reviewed


def test_diff_file_names_the_schema_rejects_are_dropped(repo, model_env, fake_model, isolated_env, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    _edit_record(repo, isolated_env, changed_files=["app.py", "../outside.py"])
    assert _history(repo, capsys)["history"]["current_diff_files"] == ["app.py"]


def test_plain_output_is_a_history_arbitrate_accepts(repo, model_env, fake_model, tmp_path, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    capsys.readouterr()
    assert main(["local-history", "--repo", str(repo)]) == 0
    text = capsys.readouterr().out
    plain = json.loads(text)
    assert plain["schema"] == 1 and len(plain["rounds"]) == 1
    assert plain["local"]["head_reviewed"] is True and plain["local"]["segment"]["reason"] == "none"
    (tmp_path / "h.json").write_text(text, encoding="utf-8")
    assert main(["arbitrate", "--history", str(tmp_path / "h.json"), "--output-dir", str(tmp_path / "out")]) == 0


def test_history_reads_runs_while_a_review_holds_the_lock(repo, model_env, fake_model, isolated_env, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    capsys.readouterr()
    with review_lock(_state(isolated_env), resolve_repo(repo).repo_id, 1.0):
        started = time.monotonic()
        assert main(["local-history", "--repo", str(repo), "--json"]) == 0
        assert time.monotonic() - started < 5
    assert "history" in json.loads(capsys.readouterr().out)


# --- selection of the change's reviews (5.9a, 5.9b) ---------------------


def test_force_push_leaves_out_the_rewritten_review(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, P1_REVIEW)
    git(repo, "commit", "-q", "--amend", "-m", "rewritten")
    _review(repo, fake_model, CLEAN_REVIEW)
    result = _history(repo, capsys)
    assert result["segment"]["reason"] == "not-ancestor" and result["segment"]["excluded_runs"] == 1
    assert "unsafe-print" not in _finding_ids(result)
    assert len(result["history"]["rounds"]) == 1


def test_rebase_onto_a_moved_base_leaves_out_the_old_review(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, P1_REVIEW)
    git(repo, "checkout", "-q", "main")
    _commit(repo, "docs/arch.md", "new main notes\n")
    git(repo, "checkout", "-q", "feature")
    git(repo, "rebase", "-q", "main")
    _review(repo, fake_model, CLEAN_REVIEW)
    result = _history(repo, capsys)
    assert result["segment"]["reason"] == "not-ancestor"
    assert "unsafe-print" not in _finding_ids(result)


def test_merging_the_base_branch_keeps_earlier_findings(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, P1_REVIEW)
    git(repo, "checkout", "-q", "main")
    _commit(repo, "docs/arch.md", "new main notes\n")
    git(repo, "checkout", "-q", "feature")
    git(repo, "merge", "-q", "--no-edit", "main")
    _review(repo, fake_model, CLEAN_REVIEW)
    result = _history(repo, capsys)
    assert result["segment"]["reason"] == "none" and len(result["history"]["rounds"]) == 2
    assert "unsafe-print" in _finding_ids(result)


def test_merging_the_base_without_a_new_review_gives_no_decision(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    git(repo, "checkout", "-q", "main")
    _commit(repo, "docs/arch.md", "new main notes\n")
    git(repo, "checkout", "-q", "feature")
    git(repo, "merge", "-q", "--no-edit", "main")
    result = _history(repo, capsys)
    assert (result["history"], result["no_decision_reason"]) == (None, "base-moved")


def test_base_name_spelling_does_not_change_the_selection(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, P2_REVIEW)
    _commit(repo, "app.py", "print('v3')\n")
    _review(repo, fake_model, CLEAN_REVIEW, "--base", "refs/heads/main")
    result = _history(repo, capsys)
    assert result["segment"]["reason"] == "none" and len(result["history"]["rounds"]) == 2


def test_branch_reuse_leaves_out_the_old_branchs_reviews(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, P1_REVIEW)
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-q", "-D", "feature")
    git(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, "other.py", "print('a different branch with the same name')\n")
    _review(repo, fake_model, CLEAN_REVIEW)
    result = _history(repo, capsys)
    assert result["segment"]["reason"] == "not-ancestor"
    assert "unsafe-print" not in _finding_ids(result)


def test_branch_name_reused_after_a_merge_gives_no_decision(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "--no-edit", "feature")
    git(repo, "branch", "-q", "-D", "feature")
    git(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, "other.py", "print('new work, same name')\n")
    result = _history(repo, capsys)
    assert (result["history"], result["no_decision_reason"]) == (None, "base-moved")


def test_only_rewritten_runs_give_no_history(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, P1_REVIEW)
    git(repo, "commit", "-q", "--amend", "-m", "rewritten, not reviewed yet")
    result = _history(repo, capsys)
    assert result["history"] is None and result["head_reviewed"] is False
    assert result["no_decision_reason"] == "no-reviews"
    assert result["segment"] == {
        "start_run_id": None,
        "start_head_sha": None,
        "excluded_runs": 1,
        "skipped_later_runs": 0,
        "reason": "not-ancestor",
    }


def test_reset_back_drops_only_the_review_of_the_abandoned_commit(repo, model_env, fake_model, capsys):
    first = _sha(repo)
    _review(repo, fake_model, CLEAN_REVIEW)
    _commit(repo, "app.py", "print('v3')\n")
    _review(repo, fake_model, P1_REVIEW)
    git(repo, "reset", "-q", "--hard", first)
    result = _history(repo, capsys)
    assert result["segment"]["reason"] == "not-ancestor" and result["segment"]["excluded_runs"] == 1
    assert result["decided_head"] == first and "unsafe-print" not in _finding_ids(result)


def test_reset_back_then_reviewed_keeps_only_the_new_review(repo, model_env, fake_model, capsys):
    first = _sha(repo)
    _commit(repo, "app.py", "print('v3')\n")
    _review(repo, fake_model, P1_REVIEW)
    git(repo, "reset", "-q", "--hard", first)
    _review(repo, fake_model, CLEAN_REVIEW)
    result = _history(repo, capsys)
    assert result["segment"]["reason"] == "not-ancestor" and len(result["history"]["rounds"]) == 1
    assert "unsafe-print" not in _finding_ids(result)


def test_explicit_head_skips_reviews_of_later_commits(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, P2_REVIEW)
    first = _sha(repo)
    _commit(repo, "app.py", "print('v3')\n")
    _review(repo, fake_model, CLEAN_REVIEW)
    result = _history(repo, capsys, "--head", first)
    assert len(result["history"]["rounds"]) == 1 and result["head_reviewed"] is True
    assert result["segment"]["reason"] == "none" and result["segment"]["skipped_later_runs"] == 1
    assert result["segment"]["excluded_runs"] == 0


@pytest.mark.parametrize("tip_review", [P1_REVIEW, CLEAN_REVIEW + "\ntrailing text"], ids=["p1", "invalid"])
def test_newer_review_of_an_older_commit_never_hides_the_tip(repo, model_env, fake_model, capsys, tip_review):
    first = _sha(repo)
    _commit(repo, "app.py", "print('v3')\n")
    _review(repo, fake_model, tip_review)  # the tip's review
    git(repo, "checkout", "-q", first)
    _review(repo, fake_model, CLEAN_REVIEW, "--head", first, "--branch", "feature")  # older commit, reviewed last
    git(repo, "checkout", "-q", "feature")
    result = _history(repo, capsys)
    assert (result["history"], result["no_decision_reason"]) == (None, "older-commit-reviewed-last")


# --- failures (5.6c, 5.9d) ----------------------------------------------------


def test_corrupt_run_record_exits_2_with_its_path(repo, model_env, fake_model, isolated_env, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    run_json = _run_dir(repo, isolated_env) / "run.json"
    run_json.write_text("{broken", encoding="utf-8")
    assert main(["local-history", "--repo", str(repo)]) == 2
    err = capsys.readouterr().err
    assert "run record is corrupt" in err and str(run_json) in err


@pytest.mark.parametrize(
    "changes, field",
    [
        ({"head_sha": "not-a-sha"}, "head_sha"),
        ({"trusted_revision": None}, "trusted_revision"),
        ({"valid": "true"}, "valid"),
        ({"finished_at": "yesterday"}, "finished_at"),
        ({"diff_truncated": 0}, "diff_truncated"),
        ({"changed_files": "app.py"}, "changed_files"),
        ({"mode": "Committed"}, "mode"),
        ({"status": None}, "status"),
        ({"status": 7}, "status"),
        ({"status": "finished"}, "status"),
    ],
)
def test_bad_field_values_are_corrupt_records(repo, model_env, fake_model, isolated_env, capsys, changes, field):
    _review(repo, fake_model, CLEAN_REVIEW)
    path = _edit_record(repo, isolated_env, **changes)
    assert main(["local-history", "--repo", str(repo)]) == 2
    err = capsys.readouterr().err
    assert "run record is corrupt" in err and field in err and str(path) in err


def test_run_id_that_could_escape_the_store_is_refused(repo, model_env, fake_model, isolated_env, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    _edit_record(repo, isolated_env, run_id="../../../../escape")
    assert main(["local-history", "--repo", str(repo)]) == 2
    assert "bad run_id" in capsys.readouterr().err


@pytest.mark.parametrize("field", ["head_sha", "trusted_revision", "run_id"])
def test_an_id_with_a_trailing_newline_is_a_corrupt_record(repo, model_env, fake_model, isolated_env, capsys, field):
    # `$` also matches before a trailing newline; such a SHA would never be found in
    # `git rev-list`, so the review would be left out silently instead of refused.
    _review(repo, fake_model, P1_REVIEW)
    record = json.loads((_run_dir(repo, isolated_env) / "run.json").read_text(encoding="utf-8"))
    _edit_record(repo, isolated_env, **{field: record[field] + "\n"})
    assert main(["local-history", "--repo", str(repo)]) == 2
    err = capsys.readouterr().err
    assert "run record is corrupt" in err and field in err


def test_copied_run_directory_is_refused(repo, model_env, fake_model, isolated_env, capsys):
    import shutil

    _review(repo, fake_model, CLEAN_REVIEW)
    source = _run_dir(repo, isolated_env)
    shutil.copytree(source, source.parent / (source.name[:-1] + ("0" if source.name[-1] != "0" else "1")))
    assert main(["local-history", "--repo", str(repo)]) == 2
    assert "does not match its directory" in capsys.readouterr().err


def test_valid_run_whose_review_lost_its_trailer_is_never_a_trailerless_round(
    repo, model_env, fake_model, isolated_env, capsys
):
    _review(repo, fake_model, P1_REVIEW)
    (_run_dir(repo, isolated_env) / "review.md").write_text("the trailer is gone\n", encoding="utf-8")
    assert main(["local-history", "--repo", str(repo)]) == 2
    assert "has no valid trailer" in capsys.readouterr().err


def test_symlinked_review_output_is_refused(repo, model_env, fake_model, isolated_env, tmp_path, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    review_md = _run_dir(repo, isolated_env) / "review.md"
    (tmp_path / "elsewhere.md").write_text(review_md.read_text(encoding="utf-8"), encoding="utf-8")
    review_md.unlink()
    review_md.symlink_to(tmp_path / "elsewhere.md")
    assert main(["local-history", "--repo", str(repo)]) == 2
    assert "must not be a symlink" in capsys.readouterr().err


def test_rounds_the_schema_rejects_exit_2_naming_the_newest_run(repo, model_env, fake_model, isolated_env, capsys):
    _review(repo, fake_model, P2_REVIEW)
    _commit(repo, "app.py", "print('v3')\n")
    _review(repo, fake_model, RESOLVED_TWICE_REVIEW)
    _commit(repo, "app.py", "print('v4')\n")
    _review(repo, fake_model, RESOLVED_TWICE_REVIEW)  # the model resolves the same finding again
    assert main(["local-history", "--repo", str(repo)]) == 2
    err = capsys.readouterr().err
    assert "rejected by the history schema" in err and str(_run_dir(repo, isolated_env) / "run.json") in err


def test_detached_head_needs_a_branch(repo, capsys):
    git(repo, "checkout", "-q", "--detach")
    assert main(["local-history", "--repo", str(repo)]) == 2
    assert "pass --branch" in capsys.readouterr().err


@pytest.mark.parametrize("argv, message", [(["--branch", "bad..name"], "not a valid branch name"), (["--pr", "0"], "positive")])
def test_bad_options_are_config_errors(repo, capsys, argv, message):
    assert main(["local-history", "--repo", str(repo), *argv]) == 2
    assert message in capsys.readouterr().err


def test_history_never_imports_dispositions():
    tree = ast.parse(Path(history_mod.__file__).read_text(encoding="utf-8"))
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names += [node.module or ""] + [alias.name for alias in node.names]
    assert names and not any("dispositions" in name for name in names)


# --- review fixes: record integrity, merges, later commits, failures after the reply ---


def test_record_whose_run_id_names_another_directory_is_refused(repo, model_env, fake_model, isolated_env, capsys):
    _review(repo, fake_model, P1_REVIEW)
    _commit(repo, "app.py", "print('v3')\n")
    _review(repo, fake_model, CLEAN_REVIEW)
    first_id = _runs(repo, isolated_env)[0]["run_id"]
    path = _edit_record(repo, isolated_env, -1, run_id=first_id)  # would read the P1 run's review
    assert main(["local-history", "--repo", str(repo)]) == 2
    err = capsys.readouterr().err
    assert "does not match its directory" in err and str(path) in err


@pytest.mark.parametrize("stamp", ["2026-13-45T25:61:61Z", "2026-02-30T10:00:00Z", "2026-12-09 10:00:00Z"])
def test_impossible_finish_time_is_refused_with_the_path(repo, model_env, fake_model, isolated_env, capsys, stamp):
    _review(repo, fake_model, CLEAN_REVIEW)
    path = _edit_record(repo, isolated_env, finished_at=stamp)
    assert main(["local-history", "--repo", str(repo)]) == 2
    err = capsys.readouterr().err
    assert "bad finished_at" in err and str(path) in err


def test_counts_that_disagree_with_the_review_are_refused(repo, model_env, fake_model, isolated_env, capsys):
    _review(repo, fake_model, P1_REVIEW)
    path = _edit_record(repo, isolated_env, counts={"p1": 0, "p2": 0, "p3": 0, "newOrOpen": 0, "resolved": 0})
    assert main(["local-history", "--repo", str(repo)]) == 2
    err = capsys.readouterr().err
    assert "do not match its review" in err and str(path) in err


def test_review_of_a_merged_in_commit_is_not_hidden(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, P1_REVIEW)  # feature's own commit has a P1
    git(repo, "checkout", "-q", "-b", "other", "main")
    _commit(repo, "other.txt", "other line\n")
    _review(repo, fake_model, CLEAN_REVIEW, "--branch", "feature")  # reviewed under feature, newer
    git(repo, "checkout", "-q", "feature")
    git(repo, "merge", "-q", "--no-edit", "other")
    result = _history(repo, capsys)
    assert result["history"] is None
    assert result["no_decision_reason"] == "reviewed-commit-outside-segment"


def test_reviews_of_later_commits_are_skipped_anywhere_in_the_walk(repo, model_env, fake_model, capsys):
    selected = _sha(repo)
    _review(repo, fake_model, P2_REVIEW)  # the selected commit, first review
    _commit(repo, "app.py", "print('v3')\n")
    _review(repo, fake_model, P1_REVIEW)  # a later commit
    git(repo, "checkout", "-q", selected)
    _review(repo, fake_model, P2_REVIEW, "--branch", "feature", "--head", selected)  # the selected commit again
    git(repo, "checkout", "-q", "feature")
    result = _history(repo, capsys, "--head", selected)
    assert result["segment"]["skipped_later_runs"] == 1
    assert result["segment"]["reason"] == "none"
    assert len(result["history"]["rounds"]) == 2


def test_failure_after_the_reply_is_an_invalid_round(repo, model_env, fake_model, monkeypatch, capsys):
    import loopkeeper.artifacts as artifacts

    _review(repo, fake_model, CLEAN_REVIEW)
    _commit(repo, "app.py", "print('v3')\n")
    fake_model.text = P1_REVIEW
    with monkeypatch.context() as patch:
        patch.setattr(artifacts, "write_artifacts", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
        assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) != 0
    result = _history(repo, capsys)
    assert [r["kind"] for r in result["history"]["rounds"]] == ["valid", "invalid"]


def test_result_names_the_decided_commit_and_base(repo, model_env, fake_model, capsys):
    reviewed = _sha(repo)
    _review(repo, fake_model, CLEAN_REVIEW)
    _commit(repo, "app.py", "print('later')\n")
    result = _history(repo, capsys)
    assert result["decided_head"] == reviewed
    assert result["base_ref"] == "main"
    assert result["trusted_revision"] == _sha(repo, "main")


def test_unresolvable_base_gives_no_decision(repo, model_env, fake_model, capsys):
    _review(repo, fake_model, CLEAN_REVIEW)
    git(repo, "branch", "-q", "-D", "main")
    result = _history(repo, capsys)
    assert (result["history"], result["no_decision_reason"]) == (None, "base-unavailable")
    assert result["decided_head"] is None
