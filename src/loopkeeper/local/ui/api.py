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
    finding_view,
    run_view,
    setup_apply_registered,
    setup_view,
    workspace_view,
)
from .jobs import JobRunner, prune_jobs, read_job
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
            "status": "planned",
            "summary": "Bounded issue triage from the dashboard.",
            "reason": "The dashboard action job is not wired yet.",
        },
        {
            "name": "arbitrate",
            "status": "planned",
            "summary": "Run the deterministic arbiter on a selected history.",
            "reason": "The dashboard action job is not wired yet.",
        },
        {
            "name": "domain-researcher",
            "status": "planned",
            "summary": "Research external facts with cited sources.",
            "reason": "The dashboard action job is not wired yet.",
        },
        {
            "name": "feasibility-researcher",
            "status": "planned",
            "summary": "Test whether a persistent finding can be satisfied in its layer.",
            "reason": "The dashboard action job is not wired yet.",
        },
        {
            "name": "impact-researcher",
            "status": "planned",
            "summary": "Trace callers and determine whether a risk is reachable.",
            "reason": "The dashboard action job is not wired yet.",
        },
        {
            "name": "precedent-researcher",
            "status": "planned",
            "summary": "Compare a design fork with established implementations.",
            "reason": "The dashboard action job is not wired yet.",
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
        if len(parts) == 4 and parts[0] == "repos" and parts[2] == "actions" and parts[3] == "arbitrate":
            if set(payload) != {"branch"} or not isinstance(payload["branch"], str):
                raise ConfigError("arbitrate action body must contain branch")
            if job_runner is not None:
                job = job_runner.submit(
                    parts[1],
                    "arbitrate",
                    {"branch": payload["branch"]},
                    partial(arbitrate_action, state, parts[1], payload["branch"], env=env),
                )
                return 202, {"job": job}
            return 200, arbitrate_action(state, parts[1], payload["branch"], env=env)
        return _error(404, "not found")
    except ConfigError as exc:
        return _config_error(exc)
    except (OSError, ValueError) as exc:
        return _error(400, str(exc))


__all__ = ["dispatch_get", "dispatch_post"]
