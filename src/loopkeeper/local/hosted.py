"""Bounded, read-only hosted pull-request discovery for the dashboard."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from collections.abc import Mapping
from pathlib import Path

from ..errors import ConfigError
from .registry import load_registry, resolve_repo
from .paths import reject_inside_work_tree
from .git import run_git

MAX_PULLS = 100
MAX_RAW_BYTES = 256 * 1024
COMMAND_TIMEOUT_SECONDS = 5.0
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_AZURE_COMPONENT_RE = re.compile(r"^[^/\x00-\x1f\x7f]+$")


def _unavailable(reason: str) -> dict[str, object]:
    return {"status": "unavailable", "reason": reason[:512], "pulls": []}


def _entry(state: Path, repo_id: str) -> tuple[dict[str, str], Path]:
    entry = load_registry(state).get(repo_id)
    if entry is None:
        raise ConfigError(f"repository {repo_id} is not registered")
    root = resolve_repo(Path(entry["path"])).root
    reject_inside_work_tree(state, root, "state directory")
    return entry, root


def _azure_target(root: Path) -> dict[str, str] | None:
    remote = (run_git(root, ["remote", "get-url", "origin"], allow_failure=True) or "").strip()
    if not remote:
        return None
    parts: list[str] = []
    organization_url = ""
    if remote.startswith("git@ssh.dev.azure.com:v3/"):
        parts = remote.split(":v3/", 1)[1].removesuffix(".git").split("/")
        organization_url = "https://dev.azure.com/" + (parts[0] if parts else "")
    else:
        parsed = urllib.parse.urlsplit(remote)
        host = (parsed.hostname or "").lower()
        path = [urllib.parse.unquote(item) for item in parsed.path.strip("/").removesuffix(".git").split("/") if item]
        if host == "dev.azure.com" and len(path) == 4 and path[2] == "_git":
            parts = [path[0], path[1], path[3]]
            organization_url = f"{parsed.scheme}://{parsed.netloc}/{path[0]}"
        elif host.endswith(".visualstudio.com") and len(path) == 3 and path[1] == "_git":
            parts = [host.split(".", 1)[0], path[0], path[2]]
            organization_url = f"{parsed.scheme}://{parsed.netloc}"
    if len(parts) != 3 or not all(_AZURE_COMPONENT_RE.fullmatch(item) for item in parts) or not organization_url:
        return None
    return {
        "provider": "azure",
        "organization": parts[0],
        "project": parts[1],
        "repository": parts[2],
        "organization_url": organization_url,
    }


def _target(entry: Mapping[str, str], root: Path) -> dict[str, str] | None:
    azure = _azure_target(root)
    if azure is not None:
        return azure
    slug = entry["slug"]
    if _SLUG_RE.fullmatch(slug):
        return {"provider": "github", "slug": slug}
    return _azure_target(root)


def _run_bounded(command: list[str], root: Path, env: Mapping[str, str]) -> tuple[int, bytes, bool, bool]:
    """Run a command while retaining at most ``MAX_RAW_BYTES + 1`` stdout bytes."""
    process = subprocess.Popen(
        command,
        cwd=root,
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    output = bytearray()
    overflow = threading.Event()

    def drain() -> None:
        assert process.stdout is not None
        while True:
            chunk = process.stdout.read(64 * 1024)
            if not chunk:
                return
            if len(output) <= MAX_RAW_BYTES:
                output.extend(chunk[: MAX_RAW_BYTES + 1 - len(output)])
            if len(output) > MAX_RAW_BYTES:
                overflow.set()

    reader = threading.Thread(target=drain, name="loopkeeper-gh-output", daemon=True)
    reader.start()
    deadline = time.monotonic() + COMMAND_TIMEOUT_SECONDS
    timed_out = False
    try:
        while True:
            reader.join(timeout=0.01)
            if overflow.is_set():
                break
            if not reader.is_alive():
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.01)
        if overflow.is_set() or timed_out:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
        else:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
    finally:
        reader.join(timeout=1)
        if process.stdout is not None:
            process.stdout.close()
    return process.returncode, bytes(output), overflow.is_set(), timed_out


def _command_json(command: list[str], root: Path, env: Mapping[str, str]) -> tuple[object | None, str | None]:
    try:
        returncode, stdout, overflow, timed_out = _run_bounded(command, root, env)
    except OSError as exc:
        return None, f"hosted lookup failed: {exc}"
    if timed_out:
        return None, "hosted lookup exceeded the dashboard deadline"
    if overflow or len(stdout) > MAX_RAW_BYTES:
        return None, "hosted response exceeded the dashboard limit"
    if returncode != 0:
        return None, f"hosted lookup failed (CLI exited {returncode})"
    try:
        return json.loads(stdout.decode("utf-8")), None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "hosted response was not valid JSON"


def pulls_view(state: Path, repo_id: str, *, env: Mapping[str, str] | None = None) -> dict[str, object]:
    """Return open GitHub PR summaries, or an explicit unavailable state.

    ``gh`` is optional. The dashboard never treats a missing CLI, an
    unauthenticated account, or a malformed response as an empty PR list.
    """
    entry, root = _entry(state, repo_id)
    target = _target(entry, root)
    if target is None:
        return _unavailable("repository is not registered with a supported hosted provider")
    if target["provider"] == "github":
        if shutil.which("gh") is None:
            return _unavailable("GitHub CLI (`gh`) is not installed")
        command = [
            "gh", "pr", "list", "--repo", target["slug"], "--state", "open", "--limit", str(MAX_PULLS),
            "--json", "number,title,headRefName,baseRefName,headRefOid,url",
        ]
    else:
        if shutil.which("az") is None:
            return _unavailable("Azure CLI (`az`) is not installed")
        command = [
            "az", "repos", "pr", "list", "--organization", target["organization_url"], "--project", target["project"],
            "--repository", target["repository"], "--status", "active", "--top", str(MAX_PULLS), "--output", "json",
        ]
    raw, error = _command_json(command, root, os.environ if env is None else env)
    if error:
        return _unavailable(error)
    if not isinstance(raw, list) or len(raw) > MAX_PULLS:
        return _unavailable("GitHub PR response had an invalid shape")
    pulls: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, dict):
            return _unavailable("GitHub PR response had an invalid entry")
        number = item.get("number") if target["provider"] == "github" else item.get("pullRequestId")
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            return _unavailable("GitHub PR response had an invalid number")
        fields: dict[str, object] = {"number": number}
        if target["provider"] == "github":
            values = {key: item.get(key) for key in ("title", "headRefName", "baseRefName", "headRefOid", "url")}
        else:
            source = str(item.get("sourceRefName") or "")
            base = str(item.get("targetRefName") or "")
            commit = item.get("lastMergeSourceCommit") if isinstance(item.get("lastMergeSourceCommit"), dict) else {}
            values = {
                "title": item.get("title"),
                "headRefName": source.removeprefix("refs/heads/"),
                "baseRefName": base.removeprefix("refs/heads/"),
                "headRefOid": commit.get("commitId", ""),
                "url": item.get("url", ""),
            }
        for key, value in values.items():
            if not isinstance(value, str) or len(value.encode("utf-8")) > 8 * 1024:
                return _unavailable(f"GitHub PR response had an invalid {key}")
            fields[key] = value
        fields["provider"] = target["provider"]
        pulls.append(fields)
    return {"status": "available", "reason": "", "provider": target["provider"], "pulls": pulls}


def pull_view(state: Path, repo_id: str, number: str, *, env: Mapping[str, str] | None = None) -> dict[str, object]:
    """Return one bounded GitHub or Azure PR with read-only evidence."""
    if not isinstance(number, str) or not number.isdigit() or not 1 <= int(number) <= 2_147_483_647:
        raise ConfigError("pull not found")
    entry, root = _entry(state, repo_id)
    target = _target(entry, root)
    if target is None:
        return {"status": "unavailable", "reason": "repository is not registered with a supported hosted provider", "pull": None}
    provider = target["provider"]
    if provider == "github":
        if shutil.which("gh") is None:
            return {"status": "unavailable", "reason": "GitHub CLI (`gh`) is not installed", "pull": None}
        command = [
            "gh", "pr", "view", number, "--repo", target["slug"], "--json",
            "number,title,body,headRefName,baseRefName,headRefOid,url,reviewDecision,reviews,comments,statusCheckRollup",
        ]
    else:
        if shutil.which("az") is None:
            return {"status": "unavailable", "reason": "Azure CLI (`az`) is not installed", "pull": None}
        command = [
            "az", "repos", "pr", "show", "--id", number, "--organization", target["organization_url"],
            "--project", target["project"], "--repository", target["repository"], "--output", "json",
        ]
    raw, error = _command_json(command, root, os.environ if env is None else env)
    if error:
        return {"status": "unavailable", "reason": error, "pull": None}
    if not isinstance(raw, dict):
        return {"status": "unavailable", "reason": "hosted response had an invalid shape", "pull": None}
    if provider == "github":
        normalized = raw
    else:
        commit = raw.get("lastMergeSourceCommit") if isinstance(raw.get("lastMergeSourceCommit"), dict) else {}
        normalized = {
            "number": raw.get("pullRequestId"),
            "title": raw.get("title"),
            "body": raw.get("description", ""),
            "headRefName": str(raw.get("sourceRefName") or "").removeprefix("refs/heads/"),
            "baseRefName": str(raw.get("targetRefName") or "").removeprefix("refs/heads/"),
            "headRefOid": commit.get("commitId", ""),
            "url": raw.get("url", ""),
            "reviewDecision": raw.get("status", ""),
            "reviews": [
                {
                    "author": {"login": reviewer.get("displayName", "")},
                    "body": "",
                    "state": reviewer.get("vote", ""),
                }
                for reviewer in raw.get("reviewers", [])
                if isinstance(reviewer, dict)
            ],
            "comments": [],
            "statusCheckRollup": [],
        }
    if not isinstance(normalized.get("number"), int) or normalized.get("number") != int(number):
        return {"status": "unavailable", "reason": "hosted response had an invalid number", "pull": None}
    required = ("title", "body", "headRefName", "baseRefName", "headRefOid", "url", "reviewDecision")
    pull: dict[str, object] = {"number": int(number), "provider": provider}
    for key in required:
        value = normalized.get(key)
        if not isinstance(value, str) or len(value.encode("utf-8")) > 16 * 1024:
            return {"status": "unavailable", "reason": f"hosted response had an invalid {key}", "pull": None}
        pull[key] = value
    for key in ("reviews", "comments", "statusCheckRollup"):
        value = normalized.get(key, [])
        if not isinstance(value, list) or len(value) > MAX_PULLS:
            return {"status": "unavailable", "reason": f"hosted response had an invalid {key}", "pull": None}
        pull[key] = value
    return {"status": "available", "reason": "", "pull": pull}


__all__ = ["pull_view", "pulls_view"]
