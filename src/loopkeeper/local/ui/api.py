"""Read-only JSON routes for the localhost dashboard."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from urllib.parse import unquote, urlsplit

from ...errors import ConfigError
from ..dashboard_service import (
    branch_views,
    change_view,
    finding_view,
    run_view,
    setup_view,
    workspace_view,
)

_GUIDE = {
    "commands": [
        {"name": "local-review", "summary": "Review a committed change with the local model gate."},
        {"name": "local-history", "summary": "Inspect the change-bound review history and segment."},
        {"name": "local-arbitrate", "summary": "Apply the deterministic arbiter to a valid local history."},
        {"name": "status", "summary": "Check trusted policy, hook, credentials and push protection."},
        {"name": "init", "summary": "Create starter files, install the hook and register the repository."},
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
    if message in {"run not found", "finding not found"} or "is not registered" in message:
        return _error(404, message)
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


__all__ = ["dispatch_get"]
