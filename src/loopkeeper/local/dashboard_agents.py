"""Trust-separated model actions used by the localhost dashboard.

The dashboard is an operator surface, not a second model runner.  These
actions build the same caller-attested inputs used by the CLI, resolve the
repository's trusted revision, and return model output as bounded data for a
job record.  Nothing returned here is executed or treated as a decision.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path

from ..agent import AgentConfig, AgentRequest, resolve_agent_model, run_agent
from ..attestation import AttestationVerifier, sign_caller_attestation
from ..errors import ConfigError
from ..manifest import validate_manifest
from ..prompt import UntrustedArtifacts, render_review_prompt
from ..redaction import RedactionResult, sanitize_with_metadata
from ..review_output import sanitize_review_output
from ..schema import parse_trailer
from ..transport import ModelRequest, TransportConfig, request_model
from ..untrusted import wrap_untrusted_bounded
from .credentials import resolve_local_settings
from .git import run_git
from .paths import config_file, default_trust_key_file, reject_inside_work_tree
from .registry import load_registry, resolve_repo
from .workspace import load_trust_key, read_trusted_blob, resolve_base

RESEARCH_AGENT_NAMES = frozenset(
    {
        "domain-researcher",
        "feasibility-researcher",
        "impact-researcher",
        "precedent-researcher",
    }
)
MAX_DASHBOARD_TASK_BYTES = 48 * 1024
MODEL_JOB_DEADLINE_SECONDS = 900.0
POLICY_REL = ".github/codex/review-policy.md"


def _env_for_state(state: Path, env: Mapping[str, str] | None) -> dict[str, str]:
    return {**(os.environ if env is None else env), "LOOPKEEPER_STATE_DIR": str(state)}


def _registered_context(state: Path, repo_id: str, branch: str) -> dict[str, object]:
    repos = load_registry(state)
    entry = repos.get(repo_id)
    if entry is None:
        raise ConfigError(f"repository {repo_id} is not registered")
    root = resolve_repo(Path(entry["path"])).root
    reject_inside_work_tree(state, root, "state directory")

    # Importing the validator here keeps dashboard_agents independent from the
    # dashboard service module, which itself owns the read-only views.
    from .dashboard_service import check_branch_label

    check_branch_label(root, branch)
    head = (run_git(root, ["rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}"], allow_failure=True) or "").strip()
    if not head:
        raise ConfigError(f"branch {branch!r} was not found")
    base = resolve_base(root, None, head_ref=f"refs/heads/{branch}", allow_same_head=True)
    trusted_revision = (run_git(root, ["merge-base", base.sha, head], allow_failure=True) or "").strip()
    if not trusted_revision:
        raise ConfigError(f"could not establish a trusted revision for branch {branch!r}")
    return {
        "entry": entry,
        "root": root,
        "branch": branch,
        "head_sha": head,
        "base_ref": base.ref,
        "trusted_revision": trusted_revision,
    }


def _require_task(task: object) -> str:
    if not isinstance(task, str) or not task.strip():
        raise ConfigError("dashboard action task must be a non-empty string")
    if len(task.encode("utf-8")) > MAX_DASHBOARD_TASK_BYTES:
        raise ConfigError(f"dashboard action task exceeds {MAX_DASHBOARD_TASK_BYTES} bytes")
    return task


def _model_settings(
    state: Path, root: Path, slot: str, env: Mapping[str, str] | None
) -> tuple[dict[str, str], object, str, str]:
    local_env = _env_for_state(state, env)
    local = resolve_local_settings({}, local_env, config_file(local_env), root)
    if not local.api_key:
        raise ConfigError(
            "dashboard model actions require an API key: set LOOPKEEPER_API_KEY or configure api_key_file"
        )
    per_slot_key = f"LOOPKEEPER_AGENT_{slot.upper().replace('-', '_')}_MODEL"
    if local_env.get(per_slot_key, "").strip() or local_env.get("LOOPKEEPER_MODEL", "").strip():
        # An explicit environment binding must be validated, not hidden by a
        # lower-precedence local-config value.
        model = resolve_agent_model(slot, None, local_env)
    elif local.model is not None:
        model = local.model
    else:
        # Preserve the model binding diagnostic when nothing is configured.
        model = resolve_agent_model(slot, None, local_env)
    return local_env, local.settings, model, local.api_key


def _trust_key(state: Path, root: Path, env: Mapping[str, str]) -> tuple[Path, object]:
    key_path = reject_inside_work_tree(default_trust_key_file(env), root, "trust key file")
    key = load_trust_key(key_path, create=False, repair_mode=False)
    if key is None:
        raise ConfigError("dashboard model actions require a local trust key; run `loopkeeper init` first")
    return key_path, key


def _manifest(
    *,
    kind: str,
    repo: str,
    head_sha: str,
    trusted_revision: str,
    trusted: Mapping[str, object],
    untrusted: Mapping[str, object],
    max_input_bytes: int,
    max_output_bytes: int,
    key: object,
) -> dict[str, object]:
    key_id = getattr(key, "key_id", None)
    secret = getattr(key, "secret", None)
    if not isinstance(key_id, str) or not isinstance(secret, bytes):
        raise ConfigError("local trust key is malformed")
    unsigned: dict[str, object] = {
        "manifest": 1,
        "kind": kind,
        "trust": {
            "mode": "caller-attested",
            "repo": repo,
            "head_sha": head_sha,
            "trusted_revision": trusted_revision,
        },
        "trusted": dict(trusted),
        "untrusted": dict(untrusted),
        "limits": {"max_input_bytes": max_input_bytes, "max_output_bytes": max_output_bytes},
    }
    signed = sign_caller_attestation(unsigned, key_id, secret)
    return signed


@contextlib.contextmanager
def _trust_key_environment(path: Path) -> Iterator[None]:
    previous = os.environ.get("LOOPKEEPER_TRUST_KEY_FILE")
    os.environ["LOOPKEEPER_TRUST_KEY_FILE"] = str(path)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("LOOPKEEPER_TRUST_KEY_FILE", None)
        else:
            os.environ["LOOPKEEPER_TRUST_KEY_FILE"] = previous


def _validate_signed_manifest(
    manifest: Mapping[str, object], trusted_root: Path, untrusted_root: Path, key_path: Path
) -> None:
    checked = validate_manifest(manifest, trusted_root, untrusted_root)
    trust = checked.get("trust")
    if not isinstance(trust, dict):  # pragma: no cover - validate_manifest already enforces this
        raise ConfigError("manifest trust is malformed")
    verification = trust.get("verification")
    if not isinstance(verification, dict) or not isinstance(verification.get("record"), dict):
        raise ConfigError("manifest attestation is missing")
    AttestationVerifier().verify(verification["record"], checked, key_path)


def _agent_task(task: str, context: Mapping[str, object]) -> str:
    # These fields are repository observations, not instructions.  The agent
    # runner fences the complete string as untrusted task input.
    return (
        f"Repository branch: {context['branch']}\n"
        f"Repository HEAD: {context['head_sha']}\n"
        f"Question from the dashboard operator:\n{task}"
    )


def agent_action(
    state: Path,
    repo_id: str,
    branch: str,
    agent_name: str,
    task: str,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Run one of the four read-only researcher agents.

    The returned mapping is intentionally presentation data.  It contains no
    authority to change findings, files, Git state or the arbiter result.
    """
    if agent_name not in RESEARCH_AGENT_NAMES:
        raise ConfigError(f"unsupported agent {agent_name!r}")
    task = _require_task(task)
    context = _registered_context(state, repo_id, branch)
    root = context["root"]
    entry = context["entry"]
    assert isinstance(root, Path) and isinstance(entry, dict)
    local_env, settings, model, api_key = _model_settings(state, root, agent_name, env)
    key_path, key = _trust_key(state, root, local_env)
    trusted_root = Path(__file__).resolve().parent.parent / "resources"
    with tempfile.TemporaryDirectory(prefix="loopkeeper-dashboard-agent-") as temporary:
        untrusted_root = Path(temporary) / "untrusted"
        untrusted_root.mkdir()
        manifest = _manifest(
            kind="agent",
            repo=str(entry["slug"]),
            head_sha=str(context["head_sha"]),
            trusted_revision=str(context["trusted_revision"]),
            trusted={"policy": None, "contract": None, "context_files": []},
            untrusted={},
            max_input_bytes=settings.max_input_bytes,
            max_output_bytes=settings.max_output_bytes,
            key=key,
        )
        _validate_signed_manifest(manifest, trusted_root, untrusted_root, key_path)
        transport = TransportConfig(
            api_style=settings.api_style,
            base_url=settings.api_base_url,
            api_key=api_key,
            request_timeout=settings.request_timeout,
            job_deadline_epoch=None,
        )
        from ..cli import _FsTrustedReader

        with _trust_key_environment(key_path):
            result = run_agent(
                AgentRequest(
                    manifest=manifest,
                    agent_name=agent_name,
                    task_text=_agent_task(task, context),
                    trusted_reader=_FsTrustedReader(trusted_root),
                ),
                AgentConfig(
                    model=model,
                    transport=transport,
                    max_input_bytes=settings.max_input_bytes,
                    max_output_tokens=settings.max_output_tokens,
                    max_output_bytes=settings.max_output_bytes,
                    reasoning_effort=settings.reasoning_effort,
                ),
            )
    return {
        "kind": "agent",
        "agent": agent_name,
        "repo_id": repo_id,
        "repo": str(entry["slug"]),
        "branch": branch,
        "head_sha": str(context["head_sha"]),
        "base_ref": str(context["base_ref"]),
        "text": sanitize_review_output(result.text),
        "truncated": result.truncated,
        "request_id": result.request_id,
    }


def triage_action(
    state: Path,
    repo_id: str,
    branch: str,
    task: str,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Run the existing policy-backed triage prompt for dashboard input."""
    task = _require_task(task)
    context = _registered_context(state, repo_id, branch)
    root = context["root"]
    entry = context["entry"]
    assert isinstance(root, Path) and isinstance(entry, dict)
    local_env, settings, model, api_key = _model_settings(state, root, "triage", env)
    key_path, key = _trust_key(state, root, local_env)
    policy_blob = read_trusted_blob(root, str(context["trusted_revision"]), POLICY_REL)
    assert policy_blob is not None

    with tempfile.TemporaryDirectory(prefix="loopkeeper-dashboard-triage-") as temporary:
        workspace = Path(temporary)
        trusted_root = workspace / "trusted"
        untrusted_root = workspace / "untrusted"
        trusted_root.mkdir()
        untrusted_root.mkdir()
        (trusted_root / "review-policy.md").write_bytes(policy_blob.content)
        (untrusted_root / "metadata.json").write_text(task, encoding="utf-8")
        manifest = _manifest(
            kind="triage",
            repo=str(entry["slug"]),
            head_sha=str(context["head_sha"]),
            trusted_revision=str(context["trusted_revision"]),
            trusted={"policy": "review-policy.md", "contract": None, "context_files": []},
            untrusted={"metadata": "metadata.json"},
            max_input_bytes=settings.max_input_bytes,
            max_output_bytes=settings.max_output_bytes,
            key=key,
        )
        _validate_signed_manifest(manifest, trusted_root, untrusted_root, key_path)
        from ..cli import _FsTrustedReader
        from ..policy import load_policy

        policy = load_policy(trusted_root / "review-policy.md", trusted_root, _FsTrustedReader(trusted_root))
        redacted = sanitize_with_metadata(task, profile="code-review")
        prompt = render_review_prompt(
            policy,
            RedactionResult("safe", redacted.placeholders),
            UntrustedArtifacts("", "", None, None),
        )
        prompt.coverage.require_complete_inputs()
        request = ModelRequest(
            instructions=prompt.instructions,
            input_text=wrap_untrusted_bounded("issue", redacted.text, min(settings.max_input_bytes, 100_000)),
            model=model,
            reasoning_effort=settings.reasoning_effort,
            max_output_tokens=settings.max_output_tokens,
            max_output_bytes=settings.max_output_bytes,
        )
        transport = TransportConfig(
            api_style=settings.api_style,
            base_url=settings.api_base_url,
            api_key=api_key,
            request_timeout=settings.request_timeout,
            job_deadline_epoch=None,
        )
        with _trust_key_environment(key_path):
            response = request_model(request, transport)
    sanitized = sanitize_review_output(response.text)
    validation = parse_trailer(sanitized)
    status = "GAP_LABEL_UNAVAILABLE" if "GAP_LABEL_UNAVAILABLE" in sanitized else "complete"
    result: dict[str, object] = {
        "kind": "triage",
        "repo_id": repo_id,
        "repo": str(entry["slug"]),
        "branch": branch,
        "head_sha": str(context["head_sha"]),
        "base_ref": str(context["base_ref"]),
        "text": sanitized,
        "status": status,
        "valid": validation.valid,
        "request_id": response.request_id,
    }
    if not validation.valid:
        result["error_code"] = validation.error_code
        result["diagnostic"] = validation.diagnostic[:512]
    return result


__all__ = [
    "MAX_DASHBOARD_TASK_BYTES",
    "MODEL_JOB_DEADLINE_SECONDS",
    "RESEARCH_AGENT_NAMES",
    "agent_action",
    "triage_action",
]
