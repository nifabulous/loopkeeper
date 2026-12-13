"""Read-only JSON routes for the localhost dashboard."""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
import json
from pathlib import Path
from urllib.parse import unquote, urlsplit

from ...errors import ConfigError
from ..dashboard_service import (
    arbitrate_action,
    branch_views,
    change_view,
    disposition_action,
    finding_view,
    review_action,
    run_view,
    setup_apply_registered,
    setup_view,
    workspace_view,
)
from ..dashboard_agents import (
    MODEL_JOB_DEADLINE_SECONDS,
    RESEARCH_AGENT_NAMES,
    MAX_DASHBOARD_TASK_BYTES,
    agent_action,
    triage_action,
)
from ..hosted import pull_view, pulls_view
from .jobs import JobRunner, prune_jobs, read_job, validate_request_id
from ..setup import SetupPlan, Step

MAX_SETUP_BODY_BYTES = 64 * 1024

_GUIDE = {
    "commands": [
        {"name": "local-review", "summary": "Review a committed change with the local model gate."},
        {"name": "local-history", "summary": "Inspect the change-bound review history and segment."},
        {"name": "local-arbitrate", "summary": "Apply the deterministic arbiter to a valid local history."},
        {"name": "status", "summary": "Check trusted policy, hook, credentials and push protection."},
        {"name": "init", "summary": "Create starter files, install the hook and register the repository."},
    ],
    "capabilities": [
        {
            "name": "triage",
            "status": "available",
            "summary": "Bounded issue triage from the dashboard.",
            "reason": "Runs the trusted base policy against operator-supplied issue context.",
        },
        {
            "name": "arbitrate",
            "status": "available",
            "summary": "Run the deterministic arbiter on a selected history.",
            "reason": "Runs without a model and keeps the arbiter as the sole decision authority.",
        },
        {
            "name": "dashboard-review",
            "status": "available",
            "summary": "Re-run a committed review for a branch.",
            "reason": "Uses the same local-review authority and records a dashboard-triggered run.",
        },
        {
            "name": "finding-actions",
            "status": "available",
            "summary": "Annotate findings and copy safe correction handoffs.",
            "reason": "Dispositions remain annotations and copied prompts are never executed.",
        },
        {
            "name": "domain-researcher",
            "status": "available",
            "summary": "Research external facts with cited sources.",
            "reason": "Runs as a bounded, caller-attested read-only agent job.",
        },
        {
            "name": "feasibility-researcher",
            "status": "available",
            "summary": "Test whether a persistent finding can be satisfied in its layer.",
            "reason": "Runs as a bounded, caller-attested read-only agent job.",
        },
        {
            "name": "impact-researcher",
            "status": "available",
            "summary": "Trace callers and determine whether a risk is reachable.",
            "reason": "Runs as a bounded, caller-attested read-only agent job.",
        },
        {
            "name": "precedent-researcher",
            "status": "available",
            "summary": "Compare a design fork with established implementations.",
            "reason": "Runs as a bounded, caller-attested read-only agent job.",
        },
        {
            "name": "verifying-executor",
            "status": "unavailable",
            "summary": "Statically inspect operator instructions without executing them.",
            "reason": "Execution stays disabled until a verified disposable sandbox attestation exists.",
        },
    ],
    "safety": [
        "Credentials stay outside the reviewed work tree and never enter review records.",
        "Model output is untrusted data and is never executed automatically.",
        "The dashboard only binds to the loopback interface and protects state-changing requests.",
    ],
}


def _parts(path: str) -> list[str] | None:
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc:
        return None
    prefix = "/api/v1/"
    if not parsed.path.startswith(prefix):
        return None
    raw = parsed.path[len(prefix) :].split("/")
    if not raw or any(part == "" for part in raw):
        return None
    decoded = [unquote(part) for part in raw]
    if any("\x00" in part for part in decoded):
        return None
    return decoded


def _error(status: int, message: str) -> tuple[int, dict[str, str]]:
    return status, {"error": message}


def _config_error(exc: ConfigError) -> tuple[int, dict[str, str]]:
    message = str(exc)
    if message in {"run not found", "finding not found", "job not found"} or "is not registered" in message:
        return _error(404, message)
    if message == "setup plan is stale; request a new preview":
        return _error(409, message)
    if message == "job request_id is already used for different input":
        return _error(409, message)
    return _error(400, message)


def dispatch_get(
    state: Path, path: str, *, env: Mapping[str, str] | None = None
) -> tuple[int, object]:
    """Dispatch a dashboard GET request without writing state or invoking a model."""
    parts = _parts(path)
    if parts is None:
        return _error(404, "not found")
    try:
        if parts == ["workspace"]:
            return 200, workspace_view(state, env=env).to_dict()
        if parts == ["guide"]:
            return 200, _GUIDE
        if len(parts) == 2 and parts[0] == "jobs":
            return 200, read_job(state, parts[1])
        if len(parts) == 3 and parts[0] == "repos" and parts[2] == "branches":
            return 200, {"branches": [item.to_dict() for item in branch_views(state, parts[1], env=env)]}
        if len(parts) == 4 and parts[0] == "repos" and parts[2] == "changes":
            return 200, change_view(state, parts[1], parts[3], env=env).to_dict()
        if len(parts) == 3 and parts[0] == "repos" and parts[2] == "pulls":
            return 200, pulls_view(state, parts[1], env=env)
        if len(parts) == 4 and parts[0] == "repos" and parts[2] == "pulls":
            return 200, pull_view(state, parts[1], parts[3], env=env)
        if len(parts) == 5 and parts[0] == "repos" and parts[2] == "findings":
            return 200, finding_view(state, parts[1], parts[3], parts[4], env=env)
        if len(parts) == 4 and parts[0] == "repos" and parts[2] == "runs":
            return 200, run_view(state, parts[1], parts[3])
        if len(parts) == 3 and parts[0] == "repos" and parts[2] == "setup":
            return 200, setup_view(state, parts[1], env=env)
        return _error(404, "not found")
    except ConfigError as exc:
        return _config_error(exc)
    except (OSError, ValueError) as exc:
        return _error(400, str(exc))


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError(f"request has duplicate field: {key}")
        result[key] = value
    return result


def _json_body(raw: bytes) -> dict[str, object]:
    if len(raw) > MAX_SETUP_BODY_BYTES:
        raise ConfigError("setup request body is too large")
    if not raw:
        return {}
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except (UnicodeDecodeError, json.JSONDecodeError, ConfigError) as exc:
        if isinstance(exc, ConfigError):
            raise
        raise ConfigError("setup request body is not valid JSON") from None
    if not isinstance(value, dict):
        raise ConfigError("setup request body must be a JSON object")
    return value


def _setup_plan(value: object) -> SetupPlan:
    if not isinstance(value, dict) or set(value) != {"repo", "root", "steps"}:
        raise ConfigError("setup plan is malformed; request a new preview")
    repo = value["repo"]
    root = value["root"]
    steps = value["steps"]
    if not isinstance(repo, str) or not isinstance(root, str) or not isinstance(steps, list) or len(steps) > 32:
        raise ConfigError("setup plan is malformed; request a new preview")
    parsed: list[Step] = []
    for step in steps:
        if not isinstance(step, dict) or set(step) != {"item", "action", "detail"}:
            raise ConfigError("setup plan is malformed; request a new preview")
        if not all(isinstance(step[key], str) for key in ("item", "action", "detail")):
            raise ConfigError("setup plan is malformed; request a new preview")
        parsed.append(Step(step["item"], step["action"], step["detail"]))
    return SetupPlan(repo, root, tuple(parsed))


def dispatch_post(
    state: Path,
    path: str,
    body: bytes,
    *,
    env: Mapping[str, str] | None = None,
    job_runner: JobRunner | None = None,
) -> tuple[int, object]:
    """Dispatch state-changing setup routes after the HTTP layer has checked CSRF."""
    parts = _parts(path)
    if parts is None:
        return _error(404, "not found")
    try:
        payload = _json_body(body)
        if parts == ["jobs", "prune"]:
            if payload:
                raise ConfigError("job prune body must be empty")
            return 200, {"pruned": prune_jobs(state)}
        if len(parts) == 4 and parts[0] == "repos" and parts[2] == "setup" and parts[3] == "preview":
            if set(payload) not in (set(), {"hook"}) or ("hook" in payload and not isinstance(payload["hook"], bool)):
                raise ConfigError("setup preview body must contain only a boolean hook field")
            return 200, setup_view(state, parts[1], env=env, hook=payload.get("hook", True))
        if len(parts) == 4 and parts[0] == "repos" and parts[2] == "setup" and parts[3] == "apply":
            if set(payload) != {"plan", "plan_digest"} or not isinstance(payload["plan_digest"], str):
                raise ConfigError("setup apply body must contain plan and plan_digest")
            plan = _setup_plan(payload["plan"])
            return 200, setup_apply_registered(state, parts[1], env, plan, payload["plan_digest"])
        if len(parts) == 6 and parts[0] == "repos" and parts[2] == "findings" and parts[5] == "disposition":
            if set(payload) != {"disposition", "note"}:
                raise ConfigError("finding disposition body must contain disposition and note")
            if not isinstance(payload["disposition"], str) or not isinstance(payload["note"], str):
                raise ConfigError("finding disposition and note must be strings")
            return 200, disposition_action(
                state,
                parts[1],
                parts[3],
                parts[4],
                payload["disposition"],
                payload["note"],
                env=env,
            )
        if len(parts) == 4 and parts[0] == "repos" and parts[2] == "actions" and parts[3] == "arbitrate":
            if set(payload) not in ({"branch"}, {"branch", "request_id"}) or not isinstance(payload["branch"], str):
                raise ConfigError("arbitrate action body must contain branch and optional request_id")
            request_id = validate_request_id(payload.get("request_id"))
            if job_runner is not None:
                job = job_runner.submit(
                    parts[1],
                    "arbitrate",
                    {"branch": payload["branch"]},
                    partial(arbitrate_action, state, parts[1], payload["branch"], env=env),
                    request_id=request_id,
                )
                return 202, {"job": job}
            return 200, arbitrate_action(state, parts[1], payload["branch"], env=env)
        if len(parts) == 4 and parts[0] == "repos" and parts[2] == "actions" and parts[3] == "review":
            if set(payload) not in ({"branch"}, {"branch", "request_id"}) or not isinstance(payload["branch"], str):
                raise ConfigError("review action body must contain branch and optional request_id")
            request_id = validate_request_id(payload.get("request_id"))
            if job_runner is not None:
                job = job_runner.submit(
                    parts[1],
                    "review",
                    {"branch": payload["branch"]},
                    partial(review_action, state, parts[1], payload["branch"], env=env),
                    deadline_seconds=MODEL_JOB_DEADLINE_SECONDS,
                    request_id=request_id,
                )
                return 202, {"job": job}
            return 200, review_action(state, parts[1], payload["branch"], env=env)
        if len(parts) == 4 and parts[0] == "repos" and parts[2] == "actions" and parts[3] == "agent":
            if set(payload) not in ({"agent", "branch", "task"}, {"agent", "branch", "task", "request_id"}):
                raise ConfigError("agent action body must contain agent, branch, task and optional request_id")
            agent_name = payload["agent"]
            branch = payload["branch"]
            task = payload["task"]
            request_id = validate_request_id(payload.get("request_id"))
            if not isinstance(agent_name, str) or agent_name not in RESEARCH_AGENT_NAMES:
                raise ConfigError(f"unsupported agent {agent_name!r}")
            if not isinstance(branch, str) or not branch:
                raise ConfigError("agent action branch must be a non-empty string")
            if not isinstance(task, str) or not task.strip():
                raise ConfigError("dashboard action task must be a non-empty string")
            if len(task.encode("utf-8")) > MAX_DASHBOARD_TASK_BYTES:
                raise ConfigError(f"dashboard action task exceeds {MAX_DASHBOARD_TASK_BYTES} bytes")
            if job_runner is not None:
                job = job_runner.submit(
                    parts[1],
                    "agent",
                    {"agent": agent_name, "branch": branch, "task": task},
                    partial(agent_action, state, parts[1], branch, agent_name, task, env=env),
                    deadline_seconds=MODEL_JOB_DEADLINE_SECONDS,
                    request_id=request_id,
                )
                return 202, {"job": job}
            return 200, agent_action(state, parts[1], branch, agent_name, task, env=env)
        if len(parts) == 4 and parts[0] == "repos" and parts[2] == "actions" and parts[3] == "triage":
            if set(payload) not in ({"branch", "task"}, {"branch", "task", "request_id"}):
                raise ConfigError("triage action body must contain branch, task and optional request_id")
            branch = payload["branch"]
            task = payload["task"]
            request_id = validate_request_id(payload.get("request_id"))
            if not isinstance(branch, str) or not branch:
                raise ConfigError("triage action branch must be a non-empty string")
            if not isinstance(task, str) or not task.strip():
                raise ConfigError("dashboard action task must be a non-empty string")
            if len(task.encode("utf-8")) > MAX_DASHBOARD_TASK_BYTES:
                raise ConfigError(f"dashboard action task exceeds {MAX_DASHBOARD_TASK_BYTES} bytes")
            if job_runner is not None:
                job = job_runner.submit(
                    parts[1],
                    "triage",
                    {"branch": branch, "task": task},
                    partial(triage_action, state, parts[1], branch, task, env=env),
                    deadline_seconds=MODEL_JOB_DEADLINE_SECONDS,
                    request_id=request_id,
                )
                return 202, {"job": job}
            return 200, triage_action(state, parts[1], branch, task, env=env)
        return _error(404, "not found")
    except ConfigError as exc:
        return _config_error(exc)
    except (OSError, ValueError) as exc:
        return _error(400, str(exc))


__all__ = ["dispatch_get", "dispatch_post"]
