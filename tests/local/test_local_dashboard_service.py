"""Dashboard views reuse CLI services and never become a second authority."""

from __future__ import annotations

import json
import os

from loopkeeper.local.dashboard_service import (
    change_view,
    plan_digest,
    setup_preview,
    workspace_view,
)
from loopkeeper.local.registry import register, resolve_repo


def test_workspace_view_exposes_registered_repository_status(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    os.environ["LOOPKEEPER_STATE_DIR"] = str(state)
    info = resolve_repo(repo)
    register(state, info)
    view = workspace_view(state)
    assert len(view.repos) == 1
    assert view.repos[0].repo_id == info.repo_id
    assert view.repos[0].slug == info.slug
    assert view.repos[0].protection in {"active", "inactive", "unprotected", "waiting-for-merge", "blocked"}


def test_change_view_contains_shared_assurance_and_runs(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    os.environ["LOOPKEEPER_STATE_DIR"] = str(state)
    info = resolve_repo(repo)
    register(state, info)
    view = change_view(state, info.repo_id, "feature")
    assert view.branch == "feature"
    assert view.assurance["freshness"] == "missing"
    assert view.runs == ()


def test_setup_preview_reuses_init_plan_and_has_stable_digest(repo, isolated_env):
    env = {**os.environ, "HOME": str(isolated_env)}
    plan = setup_preview(repo, env, hook=False)
    assert plan.steps
    assert plan_digest(plan) == plan_digest(plan)
    assert json.loads(json.dumps(plan.to_dict()))["repo"] == "local/repo"
