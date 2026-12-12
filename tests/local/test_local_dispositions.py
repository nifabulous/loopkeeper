"""Finding dispositions are durable annotations, never review authority."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from loopkeeper.cli import main
from loopkeeper.errors import ConfigError
from loopkeeper.local.registry import resolve_repo
from loopkeeper.local.runs import RUN_FIELDS, create_run_dir, write_run_record

TRAILER = (
    "# Review\n\n"
    '<!-- loopkeeper-verdict: {"schema":2,"verdict":"BLOCK","findings":['
    '{"sev":"P1","state":"NEW","file":"app.py","cat":"security","id":"unsafe-print"},'
    '{"sev":"P2","state":"NEW","file":"lib.py","cat":"functional","id":"unsafe-print"}]} -->\n'
)


def _record(run_id: str, repo_id: str, *, head_sha: str) -> dict[str, object]:
    record = {name: None for name in RUN_FIELDS}
    record.update(
        schema=1,
        run_id=run_id,
        repo_id=repo_id,
        slug="local/repo",
        trigger="cli",
        mode="committed",
        branch="feature",
        head_sha=head_sha,
        tree_sha="b" * 40,
        base_ref="refs/heads/main",
        base_sha="c" * 40,
        trusted_revision="c" * 40,
        changed_files=["app.py"],
        diff_truncated=False,
        status="complete",
        valid=True,
        verdict="BLOCK",
        counts={"p1": 1, "p2": 1, "p3": 0, "newOrOpen": 2, "resolved": 0},
        started_at="2026-01-01T00:00:00Z",
        finished_at="2026-01-01T00:01:00Z",
        exit_code=0,
        error=None,
    )
    return record


def _run_with_review(repo: Path, state: Path) -> tuple[str, Path, str]:
    info = resolve_repo(repo)
    run_id, run_dir = create_run_dir(state, info.repo_id)
    head_sha = "a" * 40
    write_run_record(run_dir, _record(run_id, info.repo_id, head_sha=head_sha))
    (run_dir / "review.md").write_text(TRAILER, encoding="utf-8")
    return run_id, run_dir, info.repo_id


def test_findings_mark_records_annotation_and_list_is_deterministic(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    run_id, _run_dir, repo_id = _run_with_review(repo, state)

    assert main(
        [
            "findings",
            "mark",
            "--repo",
            str(repo),
            "--run",
            run_id,
            "--finding",
            "unsafe-print",
            "--file",
            "app.py",
            "--category",
            "security",
            "--as",
            "fixed",
            "--note",
            "covered by regression test",
        ]
    ) == 0
    assert "marked" in capsys.readouterr().out

    assert main(["findings", "list", "--repo", str(repo), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed == [
        {
            "at": listed[0]["at"],
            "cat": "security",
            "disposition": "fixed",
            "file": "app.py",
            "id": "unsafe-print",
            "head_sha": "a" * 40,
            "note": "covered by regression test",
            "run_id": run_id,
        }
    ]
    assert listed[0]["at"].endswith("Z")
    store = state / "repos" / repo_id / "dispositions.json"
    assert store.stat().st_mode & 0o077 == 0


def test_findings_mark_disambiguates_same_id_by_file_and_category(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    run_id, _run_dir, _repo_id = _run_with_review(repo, state)

    for file_name, category, disposition in (
        ("app.py", "security", "accepted-risk"),
        ("lib.py", "functional", "false-positive"),
    ):
        assert main(
            [
                "findings",
                "mark",
                "--repo",
                str(repo),
                "--run",
                run_id,
                "--finding",
                "unsafe-print",
                "--file",
                file_name,
                "--category",
                category,
                "--as",
                disposition,
            ]
        ) == 0
        capsys.readouterr()

    assert main(["findings", "list", "--repo", str(repo), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [(item["file"], item["cat"], item["disposition"]) for item in listed] == [
        ("app.py", "security", "accepted-risk"),
        ("lib.py", "functional", "false-positive"),
    ]


def test_findings_mark_requires_a_unique_finding_identity(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    run_id, _run_dir, _repo_id = _run_with_review(repo, state)

    assert main(
        [
            "findings",
            "mark",
            "--repo",
            str(repo),
            "--run",
            run_id,
            "--finding",
            "unsafe-print",
            "--as",
            "fixed",
        ]
    ) == 2
    assert "multiple findings" in capsys.readouterr().err


def test_findings_mark_rejects_unknown_run_finding_and_oversized_note(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    run_id, _run_dir, _repo_id = _run_with_review(repo, state)

    assert main(
        [
            "findings",
            "mark",
            "--repo",
            str(repo),
            "--run",
            "missing-run",
            "--finding",
            "unsafe-print",
            "--as",
            "fixed",
        ]
    ) == 2
    assert "run" in capsys.readouterr().err

    assert main(
        [
            "findings",
            "mark",
            "--repo",
            str(repo),
            "--run",
            run_id,
            "--finding",
            "not-present",
            "--as",
            "fixed",
        ]
    ) == 2
    assert "finding" in capsys.readouterr().err

    assert main(
        [
            "findings",
            "mark",
            "--repo",
            str(repo),
            "--run",
            run_id,
            "--finding",
            "unsafe-print",
            "--as",
            "fixed",
            "--file",
            "app.py",
            "--category",
            "security",
            "--note",
            "é" * 1001,
        ]
    ) == 2
    assert "2,000" in capsys.readouterr().err


def test_findings_mark_rejects_terminal_control_characters_in_file(repo, isolated_env, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    run_id, run_dir, _repo_id = _run_with_review(repo, state)
    (run_dir / "review.md").write_text(
        '# Review\n\n<!-- loopkeeper-verdict: {"schema":2,"verdict":"BLOCK","findings":['
        '{"sev":"P1","state":"NEW","file":"app.py\\u001b[31m","cat":"security","id":"unsafe-print"}]} -->\n',
        encoding="utf-8",
    )

    assert main(
        [
            "findings",
            "mark",
            "--repo",
            str(repo),
            "--run",
            run_id,
            "--finding",
            "unsafe-print",
            "--file",
            "app.py\x1b[31m",
            "--category",
            "security",
            "--as",
            "fixed",
        ]
    ) == 2
    assert "invalid file" in capsys.readouterr().err


def test_findings_list_rejects_corrupt_or_symlinked_store(repo, isolated_env, tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    info = resolve_repo(repo)
    target = state / "repos" / info.repo_id
    target.mkdir(parents=True)
    store = target / "dispositions.json"
    store.write_text('{"schema":1,"dispositions":{}} trailing', encoding="utf-8")
    with pytest.raises(ConfigError, match="dispositions is corrupt"):
        from loopkeeper.local.dispositions import load_dispositions

        load_dispositions(state, info.repo_id)

    store.unlink()
    outside = tmp_path / "outside.json"
    outside.write_text('{"schema":1,"dispositions":{}}', encoding="utf-8")
    store.symlink_to(outside)
    with pytest.raises(ConfigError, match="symlink"):
        from loopkeeper.local.dispositions import load_dispositions

        load_dispositions(state, info.repo_id)


def test_authority_modules_do_not_import_dispositions():
    root = Path(__file__).parents[2] / "src" / "loopkeeper" / "local"
    for name in ("history.py", "memory.py", "hooks.py", "review.py"):
        source = (root / name).read_text(encoding="utf-8")
        assert "dispositions" not in source
