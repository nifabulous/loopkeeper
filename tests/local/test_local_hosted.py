"""Bounded, read-only hosted pull-request discovery."""

from __future__ import annotations

import json
import io


def test_github_pull_discovery_normalizes_bounded_readonly_fields(repo, isolated_env, tmp_path, monkeypatch):
    from loopkeeper.local import hosted
    from loopkeeper.local.registry import register, resolve_repo

    state = tmp_path / "state"
    info = resolve_repo(repo)
    register(state, info)
    monkeypatch.setattr(
        hosted,
        "load_registry",
        lambda _state: {info.repo_id: {"path": str(repo), "slug": "owner/name", "added_at": "now"}},
    )
    monkeypatch.setattr(hosted, "resolve_repo", lambda _path: info)
    monkeypatch.setattr(hosted.shutil, "which", lambda _name: "/usr/bin/gh")
    monkeypatch.setattr(
        hosted,
        "_run_bounded",
        lambda *args, **kwargs: (
            0,
            json.dumps(
                [
                    {
                        "number": 12,
                        "title": "Improve review gate",
                        "headRefName": "feature",
                        "baseRefName": "main",
                        "headRefOid": "a" * 40,
                        "url": "https://github.com/owner/name/pull/12",
                    }
                ]
            ).encode("utf-8"),
            False,
            False,
        ),
    )
    result = hosted.pulls_view(state, info.repo_id)
    assert result["status"] == "available"
    assert result["pulls"][0]["number"] == 12
    assert result["pulls"][0]["headRefOid"] == "a" * 40


def test_github_pull_discovery_rejects_oversized_stdout_while_reading(repo, isolated_env, tmp_path, monkeypatch):
    from loopkeeper.local import hosted
    from loopkeeper.local.registry import register, resolve_repo

    state = tmp_path / "state"
    info = resolve_repo(repo)
    register(state, info)
    monkeypatch.setattr(
        hosted,
        "load_registry",
        lambda _state: {info.repo_id: {"path": str(repo), "slug": "owner/name", "added_at": "now"}},
    )
    monkeypatch.setattr(hosted, "resolve_repo", lambda _path: info)
    monkeypatch.setattr(hosted.shutil, "which", lambda _name: "/usr/bin/gh")
    process = type(
        "FakeProcess",
        (),
        {
            "stdout": io.BytesIO(b"x" * (hosted.MAX_RAW_BYTES + 1)),
            "returncode": 0,
            "wait": lambda self, timeout=None: 0,
            "terminate": lambda self: setattr(self, "terminated", True),
            "kill": lambda self: setattr(self, "killed", True),
        },
    )()
    monkeypatch.setattr(hosted.subprocess, "Popen", lambda *args, **kwargs: process)
    result = hosted.pulls_view(state, info.repo_id)
    assert result["status"] == "unavailable"
    assert getattr(process, "terminated", False) is True
