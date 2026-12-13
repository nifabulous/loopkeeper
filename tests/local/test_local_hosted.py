"""Bounded, read-only hosted pull-request discovery."""

from __future__ import annotations

import json
from types import SimpleNamespace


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
    monkeypatch.setattr(hosted.shutil, "which", lambda _name: "/usr/bin/gh")
    monkeypatch.setattr(
        hosted.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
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
            stderr=b"",
        ),
    )
    result = hosted.pulls_view(state, info.repo_id)
    assert result["status"] == "available"
    assert result["pulls"][0]["number"] == 12
    assert result["pulls"][0]["headRefOid"] == "a" * 40
