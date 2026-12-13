"""Explicit, lock-protected pruning of old local review runs."""

from __future__ import annotations

import json

from loopkeeper.cli import main
from loopkeeper.local.registry import resolve_repo
from loopkeeper.local.runs import RUN_FIELDS, create_run_dir, write_run_record


def _old_run(repo, state):
    info = resolve_repo(repo)
    run_id, run_dir = create_run_dir(state, info.repo_id)
    record = {name: None for name in RUN_FIELDS}
    record.update(
        schema=1,
        run_id=run_id,
        repo_id=info.repo_id,
        slug=info.slug,
        trigger="cli",
        mode="committed",
        branch="feature",
        head_sha="a" * 40,
        tree_sha="b" * 40,
        base_ref="refs/heads/main",
        base_sha="c" * 40,
        trusted_revision="c" * 40,
        changed_files=["app.py"],
        diff_truncated=False,
        status="complete",
        valid=True,
        verdict="CLEAN",
        counts={"p1": 0, "p2": 0, "p3": 0, "newOrOpen": 0, "resolved": 0},
        started_at="2000-01-01T00:00:00Z",
        finished_at="2000-01-01T00:01:00Z",
        exit_code=0,
        error=None,
    )
    write_run_record(run_dir, record)
    return info, run_id, run_dir


def _recorded_run(repo, state, run_id: str, finished_at: str, status: str = "complete"):
    info = resolve_repo(repo)
    run_dir = state / "repos" / info.repo_id / "runs" / run_id
    run_dir.mkdir(parents=True)
    record = {name: None for name in RUN_FIELDS}
    record.update(
        schema=1,
        run_id=run_id,
        repo_id=info.repo_id,
        slug=info.slug,
        trigger="cli",
        mode="committed",
        branch="feature",
        head_sha="a" * 40,
        tree_sha="b" * 40,
        base_ref="refs/heads/main",
        base_sha="c" * 40,
        trusted_revision="c" * 40,
        changed_files=["app.py"],
        diff_truncated=False,
        status=status,
        valid=True,
        verdict="CLEAN",
        counts={"p1": 0, "p2": 0, "p3": 0, "newOrOpen": 0, "resolved": 0},
        started_at=finished_at,
        finished_at=finished_at,
        exit_code=0,
        error=None,
    )
    write_run_record(run_dir, record)
    return info, run_dir


def test_runs_prune_dry_run_reports_candidates_without_deleting(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    _info, run_id, run_dir = _old_run(repo, state)

    assert main(["runs", "prune", "--repo", str(repo), "--older-than", "0", "--keep", "0", "--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["pruned"] == 0
    assert [item["run_id"] for item in payload["candidates"]] == [run_id]
    assert run_dir.is_dir()


def test_runs_prune_requires_explicit_yes_for_noninteractive_deletion(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    _info, _run_id, run_dir = _old_run(repo, state)

    assert main(["runs", "prune", "--repo", str(repo), "--older-than", "0", "--keep", "0"]) == 2
    assert "requires --yes" in capsys.readouterr().err
    assert run_dir.is_dir()


def test_runs_prune_yes_deletes_old_run(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    _info, run_id, run_dir = _old_run(repo, state)

    assert main(
        ["runs", "prune", "--repo", str(repo), "--older-than", "0", "--keep", "0", "--yes", "--json"]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["pruned"] == 1
    assert payload["candidates"][0]["run_id"] == run_id
    assert not run_dir.exists()


def test_runs_prune_preserves_runs_referenced_by_dispositions(repo, isolated_env, tmp_path, monkeypatch, capsys):
    from loopkeeper.local.dispositions import Disposition, mark_disposition

    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    info, run_id, run_dir = _old_run(repo, state)
    mark_disposition(
        state,
        info.repo_id,
        Disposition("old-finding", "app.py", "functional", "fixed", run_id, "a" * 40, "kept", "2026-01-01T00:00:00Z"),
    )

    assert main(
        ["runs", "prune", "--repo", str(repo), "--older-than", "0", "--keep", "0", "--yes", "--json"]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["pruned"] == 0
    assert payload["candidates"] == []
    assert run_dir.is_dir()


def test_runs_prune_keep_uses_finished_time_not_directory_name(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    info, older_dir = _recorded_run(repo, state, "20990101T000000Z-aaaaaaaa", "2000-01-01T00:01:00Z")
    _info, newer_dir = _recorded_run(repo, state, "20000101T000000Z-bbbbbbbb", "2020-01-01T00:01:00Z")

    assert main(
        ["runs", "prune", "--repo", str(repo), "--older-than", "0", "--keep", "1", "--dry-run", "--json"]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [item["run_id"] for item in payload["candidates"]] == ["20990101T000000Z-aaaaaaaa"]
    assert older_dir.is_dir() and newer_dir.is_dir()


def test_runs_prune_fails_closed_on_nonterminal_status(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    _info, run_dir = _recorded_run(repo, state, "20200101T000000Z-aaaaaaaa", "2000-01-01T00:01:00Z", status="running")

    assert main(
        ["runs", "prune", "--repo", str(repo), "--older-than", "0", "--keep", "0", "--dry-run", "--json"]
    ) == 2
    assert "completed" in capsys.readouterr().err
    assert run_dir.is_dir()


def test_runs_prune_interactive_json_keeps_prompt_off_stdout(
    repo, isolated_env, tmp_path, monkeypatch, capsys
):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    _info, _run_id, _run_dir = _old_run(repo, state)
    import loopkeeper.local.runs as runs_module

    monkeypatch.setattr(runs_module.os, "isatty", lambda _fd: True)
    monkeypatch.setattr("builtins.input", lambda: "n")
    assert main(["runs", "prune", "--repo", str(repo), "--older-than", "0", "--keep", "0", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["cancelled"] is True


def test_runs_prune_rejects_an_older_than_value_that_overflows_time(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    _old_run(repo, state)

    assert main(["runs", "prune", "--repo", str(repo), "--older-than", str(10**100), "--dry-run"]) == 2
    assert "older-than" in capsys.readouterr().err
