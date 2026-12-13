"""Read-only dashboard API routes expose the shared local services."""

from __future__ import annotations

import json
import os
from urllib.parse import quote

from loopkeeper.cli import main
from loopkeeper.local.registry import register, remove_repo, resolve_repo
from loopkeeper.local.ui.api import dispatch_get, dispatch_post


def _registered(repo, state):
    info = resolve_repo(repo)
    register(state, info)
    return info


def test_workspace_and_branch_routes_return_registered_repository_views(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    info = _registered(repo, state)

    status, workspace = dispatch_get(state, "/api/v1/workspace")
    assert status == 200
    assert workspace["repos"][0]["repo_id"] == info.repo_id
    assert workspace["truncated"] is False

    status, branches = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/branches")
    assert status == 200
    assert {item["branch"] for item in branches["branches"]} >= {"main", "feature"}
    feature = next(item for item in branches["branches"] if item["branch"] == "feature")
    assert feature["freshness"] == "missing"
    assert feature["head_reviewed"] is False


def test_change_setup_and_finding_routes_use_shared_views(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    info = _registered(repo, state)

    status, change = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/changes/{quote('feature', safe='')}")
    assert status == 200
    assert change["branch"] == "feature"
    assert change["assurance"]["freshness"] == "missing"
    assert change["runs"] == []
    assert change["runs_truncated"] is False

    status, setup = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/setup")
    assert status == 200
    assert setup["status"]["repo"] == "local/repo"
    assert setup["plan"]["repo"] == "local/repo"
    assert len(setup["plan_digest"]) == 64

    status, body = dispatch_get(
        state,
        f"/api/v1/repos/{info.repo_id}/findings/{quote('feature', safe='')}/missing-finding",
    )
    assert status == 404
    assert body["error"] == "finding not found"


def test_hosted_pull_route_reports_readonly_availability(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    info = _registered(repo, state)

    status, pulls = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/pulls")
    assert status == 200
    assert pulls["status"] == "unavailable"
    assert pulls["pulls"] == []


def test_hosted_pull_detail_route_reports_readonly_availability(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    info = _registered(repo, state)

    status, detail = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/pulls/12")
    assert status == 200
    assert detail["status"] == "unavailable"
    assert detail["pull"] is None


def test_run_lookup_and_guide_are_bounded_and_unknown_routes_are_not_found(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    info = _registered(repo, state)

    status, guide = dispatch_get(state, "/api/v1/guide")
    assert status == 200
    assert {item["name"] for item in guide["commands"]} >= {"local-review", "status", "init"}
    assert "credential" in " ".join(guide["safety"]).lower()

    status, body = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/runs/not-a-run")
    assert status == 404
    assert body["error"] == "run not found"

    status, body = dispatch_get(state, "/api/v1/not-a-route")
    assert status == 404
    assert body["error"] == "not found"


def test_guide_exposes_agent_capabilities_and_executor_boundary(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    _registered(repo, state)

    status, guide = dispatch_get(state, "/api/v1/guide")
    assert status == 200
    capabilities = {item["name"]: item for item in guide["capabilities"]}
    assert {"triage", "arbitrate", "domain-researcher", "feasibility-researcher", "impact-researcher", "precedent-researcher"} <= set(capabilities)
    assert capabilities["verifying-executor"]["status"] == "unavailable"
    assert "sandbox" in capabilities["verifying-executor"]["reason"].lower()


def test_arbitrate_action_reuses_bounded_assurance_without_a_model(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    info = _registered(repo, state)

    status, result = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/actions/arbitrate",
        json.dumps({"branch": "feature"}).encode("utf-8"),
    )
    assert status == 200
    assert result["branch"] == "feature"
    assert result["decision"] is None
    assert result["reason"] == "no valid local history"

    status, body = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/actions/arbitrate",
        json.dumps({"branch": "not a branch"}).encode("utf-8"),
    )
    assert status == 400
    assert "valid branch" in body["error"]


def test_researcher_action_accepts_only_a_supported_agent(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    info = _registered(repo, state)

    status, body = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/actions/agent",
        json.dumps({"agent": "not-a-capability", "branch": "feature", "task": "trace this"}).encode("utf-8"),
    )
    assert status == 400
    assert "unsupported agent" in body["error"]


def test_researcher_action_runs_a_signed_agent_and_returns_untrusted_text(
    repo, isolated_env, tmp_path, monkeypatch, model_env
):
    from loopkeeper.agent import AgentResult
    from loopkeeper.local import dashboard_agents
    from loopkeeper.local.paths import default_trust_key_file
    from loopkeeper.local.workspace import load_trust_key

    state = tmp_path / "state"
    info = _registered(repo, state)
    load_trust_key(default_trust_key_file(os.environ), create=True, repair_mode=True)
    calls = []

    def fake_run(request, config):
        calls.append((request, config))
        return AgentResult("research memo", request_id="agent-request")

    monkeypatch.setattr(dashboard_agents, "run_agent", fake_run)
    status, result = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/actions/agent",
        json.dumps({"agent": "impact-researcher", "branch": "feature", "task": "trace callers"}).encode("utf-8"),
    )
    assert status == 200
    assert result["kind"] == "agent"
    assert result["agent"] == "impact-researcher"
    assert result["text"] == "research memo"
    assert result["request_id"] == "agent-request"
    assert calls and calls[0][0].agent_name == "impact-researcher"
    assert "trace callers" in calls[0][0].task_text


def test_researcher_action_runs_the_packaged_definition_after_attestation(
    repo, isolated_env, tmp_path, monkeypatch, model_env
):
    from loopkeeper.local.paths import default_trust_key_file
    from loopkeeper.local.workspace import load_trust_key
    from loopkeeper.transport import ModelResponse

    state = tmp_path / "state"
    info = _registered(repo, state)
    load_trust_key(default_trust_key_file(os.environ), create=True, repair_mode=True)

    def fake_request(request, config, opener=None):
        assert request.instructions.startswith("You are the impact researcher")
        assert "trace callers" in request.input_text
        return ModelResponse("packaged researcher", b"raw", False, "packaged-request")

    monkeypatch.setattr("loopkeeper.agent.request_model", fake_request)
    status, result = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/actions/agent",
        json.dumps({"agent": "impact-researcher", "branch": "feature", "task": "trace callers"}).encode("utf-8"),
    )
    assert status == 200
    assert result["text"] == "packaged researcher"
    assert result["request_id"] == "packaged-request"


def test_triage_action_uses_the_base_policy_and_returns_model_text(
    repo, isolated_env, tmp_path, monkeypatch, model_env
):
    from loopkeeper.local import dashboard_agents
    from loopkeeper.local.paths import default_trust_key_file
    from loopkeeper.local.workspace import load_trust_key
    from loopkeeper.transport import ModelResponse

    state = tmp_path / "state"
    info = _registered(repo, state)
    load_trust_key(default_trust_key_file(os.environ), create=True, repair_mode=True)
    calls = []

    def fake_request(request, config, opener=None):
        calls.append((request, config))
        return ModelResponse("triage memo", b"raw", False, "triage-request")

    monkeypatch.setattr(dashboard_agents, "request_model", fake_request)
    status, result = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/actions/triage",
        json.dumps({"branch": "feature", "task": "classify this issue"}).encode("utf-8"),
    )
    assert status == 200
    assert result["kind"] == "triage"
    assert result["text"] == "triage memo"
    assert result["request_id"] == "triage-request"
    assert calls and "classify this issue" in calls[0][0].input_text


def test_model_actions_use_the_longer_deadline_when_queued(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    info = _registered(repo, state)

    class CaptureRunner:
        def __init__(self):
            self.call = None

        def submit(self, *args, **kwargs):
            self.call = (args, kwargs)
            return {"job_id": "20261213T000000Z-abcdef12", "status": "queued"}

    runner = CaptureRunner()
    status, result = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/actions/agent",
        json.dumps({"agent": "domain-researcher", "branch": "feature", "task": "research the contract"}).encode("utf-8"),
        job_runner=runner,
    )
    assert status == 202
    assert result["job"]["status"] == "queued"
    assert runner.call is not None
    assert runner.call[0][1] == "agent"
    assert runner.call[1]["deadline_seconds"] == 900.0


def test_invalid_agent_model_binding_is_not_hidden_by_local_config(
    repo, isolated_env, tmp_path, monkeypatch
):
    from loopkeeper.local.paths import default_trust_key_file
    from loopkeeper.local.workspace import load_trust_key

    state = tmp_path / "state"
    info = _registered(repo, state)
    load_trust_key(default_trust_key_file(os.environ), create=True, repair_mode=True)
    config_dir = isolated_env / ".config" / "loopkeeper"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "local.json").write_text('{"schema": 1, "model": "configured-model"}\n', encoding="utf-8")
    monkeypatch.delenv("LOOPKEEPER_MODEL", raising=False)
    monkeypatch.setenv("LOOPKEEPER_AGENT_IMPACT_RESEARCHER_MODEL", "bad model")
    monkeypatch.setenv("LOOPKEEPER_API_KEY", "sk-test-secret-value-0123456789")

    status, body = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/actions/agent",
        json.dumps({"agent": "impact-researcher", "branch": "feature", "task": "trace callers"}).encode("utf-8"),
    )
    assert status == 400
    assert "unsupported characters" in body["error"]


def test_arbitrate_action_returns_a_decision_without_a_model_call(
    repo, isolated_env, tmp_path, monkeypatch, model_env, fake_model
):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    info = _registered(repo, state)
    fake_model.text = 'No issues.\n\n<!-- loopkeeper-verdict: {"schema":2,"verdict":"CLEAN","findings":[]} -->'
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) == 0
    fake_model.error = RuntimeError("arbiter action must not call a model")

    status, result = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/actions/arbitrate",
        json.dumps({"branch": "feature"}).encode("utf-8"),
    )
    assert status == 200
    from loopkeeper.local.git import run_git

    assert result["head_sha"] == (run_git(repo, ["rev-parse", "HEAD"]) or "").strip()
    assert result["decision"]["recommendation"] in {"MERGE-CLEAN", "MERGE-WITH-GAPS", "NEEDS-HUMAN"}
    assert result["decision"]["round_count"] == 1
    assert result["reason"] == ""


def test_setup_preview_and_apply_reuse_init_services_and_reject_stale_plans(
    repo, isolated_env, tmp_path, monkeypatch
):
    from contextlib import contextmanager

    from loopkeeper.local import dashboard_service

    state = tmp_path / "state"
    info = _registered(repo, state)
    locks = []

    @contextmanager
    def observed_lock(lock_state, lock_repo_id, timeout):
        locks.append((lock_state, lock_repo_id, timeout))
        yield

    monkeypatch.setattr(dashboard_service, "review_lock", observed_lock)

    status, preview = dispatch_post(state, f"/api/v1/repos/{info.repo_id}/setup/preview", b'{"hook":false}')
    assert status == 200
    assert len(preview["plan_digest"]) == 64
    payload = {"plan": preview["plan"], "plan_digest": preview["plan_digest"]}

    status, body = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/setup/apply",
        json.dumps({**payload, "plan_digest": "0" * 64}).encode("utf-8"),
    )
    assert status == 409
    assert body["error"] == "setup plan is stale; request a new preview"

    status, applied = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/setup/apply",
        json.dumps(payload).encode("utf-8"),
    )
    assert status == 200
    assert applied["applied"]["repo"] == "local/repo"
    assert applied["plan_digest"] == preview["plan_digest"]
    assert locks and locks[-1][0] == state and locks[-1][1] == info.repo_id

    (repo / ".github" / "codex" / "review-policy.md").unlink()
    status, body = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/setup/apply",
        json.dumps(payload).encode("utf-8"),
    )
    assert status == 409
    assert body["error"] == "setup plan is stale; request a new preview"


def test_dashboard_services_refuse_state_inside_a_registered_work_tree(repo, isolated_env):
    info = resolve_repo(repo)
    state = repo / ".loopkeeper-state"
    register(state, info)

    status, body = dispatch_get(state, "/api/v1/workspace")
    assert status == 400
    assert "outside the reviewed work tree" in body["error"]


def test_dashboard_enumeration_limits_are_explicit_and_observable(repo, isolated_env, tmp_path, monkeypatch):
    from loopkeeper.local import dashboard_service

    state = tmp_path / "state"
    info = _registered(repo, state)

    monkeypatch.setattr(dashboard_service, "MAX_WORKSPACE_REPOS", 1)
    monkeypatch.setattr(
        dashboard_service,
        "load_registry_page",
        lambda _state, _limit: (
            {info.repo_id: {"path": str(repo), "slug": info.slug, "added_at": "now"}},
            True,
        ),
    )
    status, workspace = dispatch_get(state, "/api/v1/workspace")
    assert status == 200
    assert len(workspace["repos"]) == 1
    assert workspace["truncated"] is True

    monkeypatch.setattr(dashboard_service, "MAX_BRANCH_LIST_BYTES", 1)
    status, body = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/branches")
    assert status == 400
    assert "branch listing exceeds the dashboard limit" in body["error"]


def test_registry_page_reads_only_a_bounded_prefix(tmp_path):
    from loopkeeper.local.registry import load_registry_page

    state = tmp_path / "state"
    state.mkdir()
    entries = {
        f"{index:016x}": {"path": f"/repo/{index}", "slug": f"local/{index}", "added_at": "now"}
        for index in range(5)
    }
    (state / "registry.json").write_text(json.dumps({"schema": 1, "repos": entries}), encoding="utf-8")

    page, truncated = load_registry_page(state, 2)
    assert list(page) == ["0000000000000000", "0000000000000001"]
    assert truncated is True


def test_branch_and_finding_routes_surface_a_completed_local_review(
    repo, isolated_env, tmp_path, monkeypatch, model_env, fake_model
):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    info = _registered(repo, state)
    fake_model.text = (
        "Found one issue.\n\n"
        '<!-- loopkeeper-verdict: {"schema":2,"verdict":"BLOCK","findings":['
        '{"sev":"P2","state":"NEW","file":"app.py","cat":"functional","id":"v2-print"}]} -->'
    )
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) == 0

    status, branches = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/branches")
    assert status == 200
    feature = next(item for item in branches["branches"] if item["branch"] == "feature")
    assert feature["run_count"] == 1
    assert feature["head_reviewed"] is True

    status, change = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/changes/feature")
    assert status == 200
    run_id = change["runs"][0]["run_id"]
    assert change["assurance"]["findings"][0]["id"] == "v2-print"

    status, run = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/runs/{run_id}")
    assert status == 200
    assert run["run_id"] == run_id

    status, finding = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/findings/feature/v2-print")
    assert status == 200
    assert finding["finding"]["id"] == "v2-print"

    from loopkeeper.local import dashboard_service

    monkeypatch.setattr(dashboard_service, "MAX_CHANGE_RUNS", 0)
    status, limited_change = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/changes/feature")
    assert status == 200
    assert limited_change["runs"] == []
    assert limited_change["runs_truncated"] is True

    assert remove_repo(state, info.repo_id, purge=False).unregistered is True
    status, body = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/runs/{run_id}")
    assert status == 404
    assert body["error"] == f"repository {info.repo_id} is not registered"


def test_finding_disposition_action_reuses_cli_annotation_authority(
    repo, isolated_env, tmp_path, monkeypatch, model_env, fake_model
):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    info = _registered(repo, state)
    fake_model.text = (
        "Found one issue.\n\n"
        '<!-- loopkeeper-verdict: {"schema":2,"verdict":"BLOCK","findings":['
        '{"sev":"P2","state":"NEW","file":"app.py","cat":"functional","id":"v2-print"}]} -->'
    )
    assert main(["local-review", "--repo", str(repo), "--committed", "--base", "main"]) == 0
    before_status, before = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/changes/feature")
    assert before_status == 200

    status, result = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/findings/feature/v2-print/disposition",
        json.dumps({"disposition": "accepted-risk", "note": "tracked by the team"}).encode("utf-8"),
    )
    assert status == 200
    assert result["finding"]["id"] == "v2-print"
    assert result["disposition"]["disposition"] == "accepted-risk"
    assert result["disposition"]["note"] == "tracked by the team"

    after_status, after = dispatch_get(state, f"/api/v1/repos/{info.repo_id}/changes/feature")
    assert after_status == 200
    assert after["assurance"]["gate"] == before["assurance"]["gate"]
    assert after["assurance"]["arbiter"] == before["assurance"]["arbiter"]


def test_review_action_queues_a_dashboard_review_job(repo, isolated_env, tmp_path):
    state = tmp_path / "state"
    info = _registered(repo, state)

    class CaptureRunner:
        def __init__(self):
            self.call = None

        def submit(self, *args, **kwargs):
            self.call = (args, kwargs)
            return {"job_id": "20261213T000000Z-abcdef12", "status": "queued"}

    runner = CaptureRunner()
    status, result = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/actions/review",
        json.dumps({"branch": "feature", "request_id": "review-request-1"}).encode("utf-8"),
        job_runner=runner,
    )
    assert status == 202
    assert result["job"]["status"] == "queued"
    assert runner.call is not None
    assert runner.call[0][1] == "review"
    assert runner.call[0][2] == {"branch": "feature"}
    assert runner.call[1]["request_id"] == "review-request-1"


def test_review_action_records_a_fresh_committed_run(repo, isolated_env, tmp_path, monkeypatch, model_env, fake_model):
    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    info = _registered(repo, state)
    fake_model.text = 'No issues.\n\n<!-- loopkeeper-verdict: {"schema":2,"verdict":"CLEAN","findings":[]} -->'

    status, result = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/actions/review",
        json.dumps({"branch": "feature"}).encode("utf-8"),
    )
    assert status == 200
    assert result["kind"] == "review"
    assert result["branch"] == "feature"
    assert result["run"]["trigger"] == "dashboard"
    assert result["run"]["mode"] == "committed"
    assert result["run"]["valid"] is True


def test_review_action_binds_the_review_to_the_resolved_commit(
    repo, isolated_env, tmp_path, monkeypatch, model_env, fake_model
):
    from loopkeeper.local import review as review_module

    state = tmp_path / "state"
    monkeypatch.setenv("LOOPKEEPER_STATE_DIR", str(state))
    info = _registered(repo, state)
    fake_model.text = 'No issues.\n\n<!-- loopkeeper-verdict: {"schema":2,"verdict":"CLEAN","findings":[]} -->'
    captured = {}
    real_review = review_module._review

    def observed_review(args, env, known_secrets):
        captured["head"] = args.head
        return real_review(args, env, known_secrets)

    monkeypatch.setattr(review_module, "_review", observed_review)
    status, result = dispatch_post(
        state,
        f"/api/v1/repos/{info.repo_id}/actions/review",
        json.dumps({"branch": "feature"}).encode("utf-8"),
    )
    assert status == 200
    assert captured["head"] == result["head_sha"]
    assert len(captured["head"]) == 40


def test_run_directory_scan_stops_after_limit_sentinel(repo, isolated_env, tmp_path, monkeypatch):
    from loopkeeper.local import dashboard_service

    info = resolve_repo(repo)
    state = tmp_path / "state"
    runs_root = state / "repos" / info.repo_id / "runs"
    runs_root.mkdir(parents=True)
    for index in range(5):
        (runs_root / f"20261212T000000{index:06d}Z-{index + 1:08x}").mkdir()

    real_scandir = dashboard_service.os.scandir
    seen = 0
    limit = 2

    def guarded_scandir(path):
        iterator = real_scandir(path)

        class GuardedIterator:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                iterator.close()

            def __iter__(self):
                return self

            def __next__(self):
                nonlocal seen
                item = next(iterator)
                seen += 1
                assert seen <= limit + 1
                return item

        return GuardedIterator()

    monkeypatch.setattr(dashboard_service.os, "scandir", guarded_scandir)
    candidates, truncated = dashboard_service._run_directories(state, info.repo_id, limit)
    assert len(candidates) == limit + 1
    assert truncated is True
    assert seen == limit + 1
