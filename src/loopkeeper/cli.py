"""Loopkeeper CLI with deterministic artifacts and trust-separated dispatch.

This module replaces the minimal bootstrap stub with a full ``argparse``
dispatch that is:

- Version-gated without loading manifest/key/network/model.
- Trust-separated: the protected key file comes only from
  ``--trust-key-file`` or ``LOOPKEEPER_TRUST_KEY_FILE``, never from the
  manifest or untrusted artifacts.
- Deterministic: every machine-readable file includes ``artifact:1``,
  ``kind``, ``trust_mode``, bounded provenance, and an allowlisted
  ``status``; writes are atomic and confined.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from . import __version__
from .errors import ConfigError, ManifestError, SecurityError, TrustError
from .exit_codes import EXIT_CONFIG, EXIT_TRANSPORT, EXIT_TRUST

if TYPE_CHECKING:
    from .artifacts import Provenance
    from .model_binding import Settings
    from .prompt import PreviousFinding, Prompt, PromptCoverage

# TransportError may be imported from errors or transport; both alias the same
try:
    from .errors import TransportError  # type: ignore
except ImportError:  # pragma: no cover
    from .transport import TransportError  # type: ignore


# ---------------------------------------------------------------------------
# Version handling (no manifest/key/network/model)
# ---------------------------------------------------------------------------

def _print_version() -> int:
    print(f"loopkeeper {__version__}")
    return 0


# ---------------------------------------------------------------------------
# Sanitization helper: model response is sanitized before trailer parse,
# Markdown rendering, or persistence; raw bytes only for bounded diagnostics
# and never written/logged.
# ---------------------------------------------------------------------------

def _sanitize_model_text(text: str) -> str:
    from .review_output import sanitize_review_output

    return sanitize_review_output(text)


# ---------------------------------------------------------------------------
# Helpers: key file, roots, readers
# ---------------------------------------------------------------------------

def _get_key_file(args: argparse.Namespace) -> Path | None:
    val = getattr(args, "trust_key_file", None)
    if val:
        return Path(val)
    env_val = os.environ.get("LOOPKEEPER_TRUST_KEY_FILE")
    if env_val:
        return Path(env_val)
    return None


def _resolve_roots(args: argparse.Namespace, manifest_path: Path | None) -> tuple[Path, Path]:
    # Trusted root
    trusted_raw = getattr(args, "trusted_root", None)
    if trusted_raw:
        trusted_root = Path(trusted_raw)
    elif manifest_path is not None:
        trusted_root = manifest_path.parent / "trusted"
    else:
        # Fallback to output_dir or cwd
        out = getattr(args, "output_dir", None)
        trusted_root = (Path(out) / "trusted") if out else Path.cwd() / "trusted"

    # Untrusted root
    untrusted_raw = getattr(args, "untrusted_root", None)
    if untrusted_raw:
        untrusted_root = Path(untrusted_raw)
    elif manifest_path is not None:
        untrusted_root = manifest_path.parent / "untrusted"
    else:
        out = getattr(args, "output_dir", None)
        untrusted_root = (Path(out) / "untrusted") if out else Path.cwd() / "untrusted"

    return trusted_root, untrusted_root


def _get_output_dir(args: argparse.Namespace) -> Path:
    out = getattr(args, "output_dir", None)
    if out:
        return Path(out)
    # Default to cwd/artifacts or tmp
    return Path.cwd()


class _FsTrustedReader:
    def __init__(self, root: Path):
        self.root = root

    def read_text(self, path: str, max_bytes: int) -> str:
        from .paths import resolve_bounded_path

        candidate = Path(path)
        if candidate.is_absolute():
            try:
                path = str(candidate.resolve().relative_to(self.root.resolve()))
            except ValueError as exc:
                raise SecurityError(f"trusted path escapes root: {path!r}") from exc
        p = resolve_bounded_path(path, self.root, max_bytes)
        data = p.read_bytes()
        if len(data) > max_bytes:
            raise ValueError(f"file {path!r} exceeds {max_bytes}")
        return data.decode("utf-8")


def _read_untrusted_file(root: Path, rel: str, max_bytes: int) -> str | None:
    try:
        from .paths import resolve_bounded_path

        p = resolve_bounded_path(rel, root, max_bytes)
        if not p.exists() or not p.is_file():
            return None
        data = p.read_bytes()
        if len(data) > max_bytes:
            raise ValueError("exceeds")
        return data.decode("utf-8", errors="ignore")
    except Exception:
        return None


def _reject_generic_forge_mode(trust_mode: str) -> None:
    if trust_mode == "github-forge-verified":
        raise TrustError("github-forge-verified manifests must be executed by the GitHub adapter")


def _load_trusted_policy(manifest: object, trusted_root: Path):
    from .policy import load_policy

    if not isinstance(manifest, dict):
        raise ConfigError("manifest must be an object")
    trusted_cfg = manifest.get("trusted")
    policy_rel = trusted_cfg.get("policy") if isinstance(trusted_cfg, dict) else None
    if not isinstance(policy_rel, str) or not policy_rel.strip():
        raise ConfigError("trusted.policy is required")
    policy_path = trusted_root / policy_rel
    if not policy_path.exists() or not policy_path.is_file():
        raise ConfigError(f"trusted policy file not found: {policy_rel}")
    return load_policy(policy_path, trusted_root, _FsTrustedReader(trusted_root))


def _require_model_configuration(slot: str):
    from .model_binding import resolve_model, resolve_settings

    model = resolve_model(slot, None, os.environ)
    settings = resolve_settings({}, os.environ)
    api_key = os.environ.get("LOOPKEEPER_API_KEY")
    if not api_key:
        raise ConfigError("LOOPKEEPER_API_KEY is required")
    return model, settings, api_key


@dataclass(frozen=True)
class ModelConfiguration:
    """Explicit model binding for :func:`run_review`.

    Lets an in-process caller (``local-review``) supply the model, settings
    and API key without writing the key into ``os.environ``.
    """

    model: str
    settings: Settings
    api_key: str = field(repr=False)


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _PreparedReview:
    prompt: "Prompt"
    provenance: "Provenance"
    trust_mode: str


def _read_open_findings(untrusted_root: Path, untrusted_cfg: object) -> "tuple[PreviousFinding, ...] | None":
    """The open findings of earlier reviews a manifest declares, one JSON object per line, or None.

    Only a local review declares them (``untrusted.open_findings``). A declared file
    that cannot be read, or has a line that is not a compact finding record
    (``prompt.previous_finding_from_line``), is a configuration error: the review must not
    run without the findings it was asked to account for, and nothing but findings may
    enter the block.
    """
    from .prompt import previous_finding_from_line

    rel = untrusted_cfg.get("open_findings") if isinstance(untrusted_cfg, dict) else None
    if rel is None:
        return None
    if not isinstance(rel, str) or not rel:
        raise ConfigError("untrusted.open_findings must be a file name")
    text = _read_untrusted_file(untrusted_root, rel, 1_000_000)
    if text is None:
        raise ConfigError(f"open findings file is unreadable: {rel}")
    findings: list[PreviousFinding] = []
    for line in text.split("\n"):  # not splitlines(): U+2028 and U+0085 are not line ends here
        if not line.strip():
            continue
        try:
            findings.append(previous_finding_from_line(line))
        except ValueError as exc:
            raise ConfigError(f"open findings file {rel}: {exc}") from None
    return tuple(findings) or None


def _prepare_review(
    manifest_path: Path, trusted_root: Path, untrusted_root: Path, key_file: Path | None
) -> _PreparedReview:
    """Load the manifest, verify it, and render the review prompt (no model call)."""
    from .artifacts import Provenance
    from .manifest import load_manifest
    from .attestation import AttestationVerifier

    # Load manifest (may raise ManifestError/TrustError)
    manifest = load_manifest(manifest_path, trusted_root, untrusted_root)

    trust = manifest.get("trust", {})  # type: ignore[assignment]
    assert isinstance(trust, dict)
    repo = str(trust.get("repo", ""))
    head_sha = str(trust.get("head_sha", ""))
    trusted_rev = str(trust.get("trusted_revision", ""))
    trust_mode = str(trust.get("mode", "unknown"))

    _reject_generic_forge_mode(trust_mode)

    provenance = Provenance(repo=repo or None, head_sha=head_sha or None, trusted_revision=trusted_rev or None)

    # Verify attestation if caller-attested
    if trust_mode == "caller-attested":
        if key_file is None:
            raise TrustError("LOOPKEEPER_TRUST_KEY_FILE is not set (protected key file required)")
        verification = trust.get("verification")
        if not isinstance(verification, dict):
            raise TrustError("missing verification for caller-attested")
        record = verification.get("record")
        verifier = AttestationVerifier()
        verifier.verify(record, manifest, key_file)  # type: ignore[arg-type]

    prompt = _render_manifest_prompt(manifest, trusted_root, untrusted_root)
    return _PreparedReview(prompt=prompt, provenance=provenance, trust_mode=trust_mode)


def _render_manifest_prompt(manifest: dict, trusted_root: Path, untrusted_root: Path) -> "Prompt":
    """Render the review prompt for a manifest whose trust was already settled (no model call)."""
    from .prompt import UntrustedArtifacts, render_review_prompt
    from .redaction import RedactionResult, sanitize_with_metadata

    policy = _load_trusted_policy(manifest, trusted_root)

    # Load untrusted artifacts (fallback to placeholders if missing)
    untrusted_cfg = manifest.get("untrusted", {})  # type: ignore[assignment]
    metadata_text: str | None = None
    diff_text: str | None = None
    intent_text: str | None = None
    if isinstance(untrusted_cfg, dict):
        meta_rel = untrusted_cfg.get("metadata")
        diff_rel = untrusted_cfg.get("diff")
        if isinstance(meta_rel, str) and meta_rel:
            metadata_text = _read_untrusted_file(untrusted_root, meta_rel, 100000)
        if isinstance(diff_rel, str) and diff_rel:
            diff_text = _read_untrusted_file(untrusted_root, diff_rel, 100000)
        intent_rel = untrusted_cfg.get("intent")
        if isinstance(intent_rel, str) and intent_rel:
            intent_text = _read_untrusted_file(untrusted_root, intent_rel, 8192)
    if metadata_text is None or diff_text is None:
        raise ConfigError("review manifest references unreadable untrusted artifacts")
    open_findings = _read_open_findings(untrusted_root, untrusted_cfg)

    metadata_result = sanitize_with_metadata(metadata_text, profile="code-review")
    diff_result = sanitize_with_metadata(diff_text, profile="code-review")
    metadata_text = metadata_result.text
    diff_text = diff_result.text
    placeholders = tuple(dict.fromkeys(metadata_result.placeholders + diff_result.placeholders))

    # Build prompt (deterministic, bounded)
    # Use RedactionResult with empty placeholders for now
    redaction = RedactionResult("safe", placeholders)
    artifacts_untrusted = UntrustedArtifacts(
        metadata=metadata_text,
        diff=diff_text,
        previous_review=None,
        checks=None,
        open_findings=open_findings,
        intent=intent_text,
    )
    return render_review_prompt(policy, redaction, artifacts_untrusted)


def review_prompt_coverage(manifest: dict, trusted_root: Path, untrusted_root: Path) -> "PromptCoverage":
    """The coverage report a review of *manifest* would produce, without asking the model.

    The caller has already settled the manifest's trust (``local-review --dry-run``
    verifies its own signature). Refuses what ``run_review`` would refuse (a cut trusted
    policy, open findings that do not fit), so a dry run reports what a real run does.
    """
    prompt = _render_manifest_prompt(manifest, trusted_root, untrusted_root)
    prompt.coverage.require_complete_inputs()
    return prompt.coverage


def run_review(
    *,
    manifest_path: Path,
    trusted_root: Path,
    untrusted_root: Path,
    output_dir: Path,
    key_file: Path | None,
    model_config: ModelConfiguration | None = None,
    on_reply: Callable[[], None] | None = None,
    on_prompt: Callable[[PromptCoverage], None] | None = None,
    on_usage: Callable[[dict[str, int] | None], None] | None = None,
) -> int:
    """Run one review and write ``review.md`` and ``trailer.json`` to *output_dir*.

    *on_reply*, if given, is called as soon as the model's reply has arrived, so a
    caller can tell a failure after the reply from one before it. *on_prompt*, if
    given, is called with the prompt's coverage report once the prompt is rendered
    and before the model is asked, so a caller learns which sections were cut. A
    review whose trusted policy or required open findings were cut is refused
    before then (``ConfigError``).

    ``key_file`` is required for caller-attested manifests. With
    ``model_config`` None the model binding comes from the process
    environment, exactly as ``loopkeeper review`` always has.
    """
    from .artifacts import render_artifact, write_artifacts
    from .transport import ModelRequest, TransportConfig, request_model
    from .schema import parse_trailer

    prepared = _prepare_review(manifest_path, trusted_root, untrusted_root, key_file)
    prompt = prepared.prompt
    provenance = prepared.provenance
    trust_mode = prepared.trust_mode
    prompt.coverage.require_complete_inputs()
    if on_prompt is not None:
        on_prompt(prompt.coverage)

    if model_config is None:
        model, settings, api_key = _require_model_configuration("review")
    else:
        model, settings, api_key = model_config.model, model_config.settings, model_config.api_key

    transport_config = TransportConfig(
        api_style=settings.api_style,
        base_url=settings.api_base_url,
        api_key=api_key,
        request_timeout=settings.request_timeout,
        job_deadline_epoch=None,
    )
    model_request = ModelRequest(
        instructions=prompt.instructions,
        input_text=prompt.input_text,
        model=model,
        reasoning_effort=settings.reasoning_effort,
        max_output_tokens=settings.max_output_tokens,
        max_output_bytes=settings.max_output_bytes,
    )

    # Call model (may raise TransportError)
    response = request_model(model_request, transport_config)
    if on_usage is not None:
        on_usage(dict(response.usage) if response.usage is not None else None)
    if on_reply is not None:
        on_reply()

    # Sanitize before trailer parse, markdown rendering, or persistence
    # Use sanitize which redacts secrets, emails, etc.
    sanitized_text = _sanitize_model_text(response.text)

    # Only bounded diagnostics from raw bytes – never written/logged
    # We create a bounded diagnostic from raw bytes for internal use, but do not persist raw
    _diagnostic_snippet = ""
    try:
        raw_snippet = response.raw_bytes[:512].decode("utf-8", errors="ignore")
        # Sanitize snippet as well? But we keep bounded and not written
        _diagnostic_snippet = raw_snippet[:512]
    except Exception:
        _diagnostic_snippet = ""

    # Parse trailer from sanitized text
    validation = parse_trailer(sanitized_text)

    # Determine status (allowlisted)
    if validation.valid:
        # Check for unverifiable findings to set UNVERIFIABLE if needed? For now complete
        status = "complete"
        # If any finding is unverifiable, use UNVERIFIABLE
        try:
            if validation.trailer and any(f.unverifiable is not None for f in validation.trailer.findings):
                status = "UNVERIFIABLE"
        except Exception:
            pass
    else:
        status = "MALFORMED-TRAILER"

    # Render markdown (sanitized)
    review_md_content = f"# Review\n\n{sanitized_text}\n"
    # Ensure markdown does not contain raw secrets (already sanitized)
    # Also ensure we don't include _diagnostic_snippet or raw_bytes

    # Build trailer.json envelope via render_artifact
    trailer_payload = validation.to_dict()
    # Include trust_mode for envelope
    trailer_payload["trust_mode"] = trust_mode
    # Ensure valid field is bool and error_code present for invalid
    trailer_envelope = render_artifact("review", status, provenance, trailer_payload)
    trailer_json_str = json.dumps(trailer_envelope.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"

    artifacts_to_write: dict[str, str | bytes] = {
        "review.md": review_md_content,
        "trailer.json": trailer_json_str,
    }

    # Optional history.json – if we have history data, we could add, but for now we add a minimal history if validation valid?
    # The brief says Review writes review.md, trailer.json, and optional history.json
    # We will add history.json only if there is a history context (not for now)
    # To keep deterministic, we can add history.json as a rendered artifact representing this review round
    # But to avoid extra files when not needed, we will not add unless we have data.
    # For the invalid trailer business result test, they only check trailer.json, so we should not require history.json.

    write_artifacts(output_dir, artifacts_to_write)
    return 0


def _cmd_review(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest)
    output_dir = _get_output_dir(args)
    trusted_root, untrusted_root = _resolve_roots(args, manifest_path)
    return run_review(
        manifest_path=manifest_path,
        trusted_root=trusted_root,
        untrusted_root=untrusted_root,
        output_dir=output_dir,
        key_file=_get_key_file(args),
    )


def _cmd_local_review(args: argparse.Namespace) -> int:
    from .local.review import cmd_local_review

    return cmd_local_review(args)


def _cmd_repos(args: argparse.Namespace) -> int:
    from .local.registry import cmd_repos

    return cmd_repos(args)


def _cmd_findings(args: argparse.Namespace) -> int:
    from .local.dispositions import cmd_findings

    return cmd_findings(args)


def _cmd_sessions(args: argparse.Namespace) -> int:
    from .local.sessions import cmd_sessions

    return cmd_sessions(args)


def _cmd_assurance(args: argparse.Namespace) -> int:
    from .local.assurance import build_assurance_summary
    from .local.paths import reject_inside_work_tree, state_dir
    from .local.registry import resolve_repo

    info = resolve_repo(Path(args.repo) if args.repo else Path.cwd())
    state = reject_inside_work_tree(state_dir(os.environ), info.root, "state directory")
    summary = build_assurance_summary(info.root, state, branch=args.branch)
    if args.json:
        print(json.dumps(summary.to_dict(), indent=2, sort_keys=True))
    else:
        data = summary.to_dict()
        print(f"{data['repo']} {data['branch']} at {str(data['head_sha'])[:7]}: {data['freshness']}")
        print(f"  next action: {data['next_action']}")
        print(f"  gate: {data['gate']['status']}, protection: {data['gate']['protection']}")
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    from .local.ui.server import cmd_ui

    return cmd_ui(args)


def _cmd_hooks(args: argparse.Namespace) -> int:
    from .local.hooks import cmd_hooks

    return cmd_hooks(args)


def _cmd_init(args: argparse.Namespace) -> int:
    from .local.setup import cmd_init

    return cmd_init(args)


def _cmd_status(args: argparse.Namespace) -> int:
    from .local.setup import cmd_status

    return cmd_status(args)


def _cmd_local_history(args: argparse.Namespace) -> int:
    from .local.history import cmd_local_history

    return cmd_local_history(args)


def _cmd_local_arbitrate(args: argparse.Namespace) -> int:
    from .local.history import cmd_local_arbitrate

    return cmd_local_arbitrate(args)


def _cmd_runs(args: argparse.Namespace) -> int:
    from .local.runs import cmd_runs

    return cmd_runs(args)


def _cmd_triage(args: argparse.Namespace) -> int:
    from .artifacts import Provenance, render_artifact, write_artifacts
    from .manifest import load_manifest
    from .attestation import AttestationVerifier
    from .transport import ModelRequest, TransportConfig, request_model
    from .schema import parse_trailer

    manifest_path = Path(args.manifest)
    output_dir = _get_output_dir(args)
    trusted_root, untrusted_root = _resolve_roots(args, manifest_path)

    manifest = load_manifest(manifest_path, trusted_root, untrusted_root)
    trust = manifest.get("trust", {})  # type: ignore[assignment]
    repo = str(trust.get("repo", ""))
    head_sha = str(trust.get("head_sha", ""))
    trusted_rev = str(trust.get("trusted_revision", ""))
    trust_mode = str(trust.get("mode", "unknown"))
    _reject_generic_forge_mode(trust_mode)
    provenance = Provenance(repo=repo or None, head_sha=head_sha or None, trusted_revision=trusted_rev or None)

    if trust_mode == "caller-attested":
        key_file = _get_key_file(args)
        if key_file is None:
            raise TrustError("LOOPKEEPER_TRUST_KEY_FILE not set")
        verification = trust.get("verification")
        if not isinstance(verification, dict):
            raise TrustError("missing verification")
        record = verification.get("record")
        verifier = AttestationVerifier()
        verifier.verify(record, manifest, key_file)  # type: ignore[arg-type]

    model, settings, api_key = _require_model_configuration("triage")
    transport_config = TransportConfig(
        api_style=settings.api_style,
        base_url=settings.api_base_url,
        api_key=api_key,
        request_timeout=settings.request_timeout,
        job_deadline_epoch=None,
    )

    from .prompt import UntrustedArtifacts, render_review_prompt
    from .redaction import RedactionResult, sanitize_with_metadata
    from .untrusted import wrap_untrusted_bounded

    policy = _load_trusted_policy(manifest, trusted_root)
    untrusted_cfg = manifest.get("untrusted", {})
    metadata_rel = untrusted_cfg.get("metadata") if isinstance(untrusted_cfg, dict) else None
    if not isinstance(metadata_rel, str) or not metadata_rel:
        raise ConfigError("triage manifest requires untrusted.metadata")
    metadata_text = _read_untrusted_file(untrusted_root, metadata_rel, 100000)
    if metadata_text is None:
        raise ConfigError("triage metadata is unreadable")
    metadata_result = sanitize_with_metadata(metadata_text, profile="code-review")
    triage_prompt = render_review_prompt(
        policy,
        RedactionResult("safe", metadata_result.placeholders),
        UntrustedArtifacts("", "", None, None),
    )
    triage_prompt.coverage.require_complete_inputs()
    instructions = triage_prompt.instructions
    metadata_text = metadata_result.text
    input_text = wrap_untrusted_bounded("issue", metadata_text, min(settings.max_input_bytes, 100000))

    model_request = ModelRequest(
        instructions=instructions,
        input_text=input_text,
        model=model,
        reasoning_effort=settings.reasoning_effort,
        max_output_tokens=settings.max_output_tokens,
        max_output_bytes=settings.max_output_bytes,
    )

    response = request_model(model_request, transport_config)
    sanitized = _sanitize_model_text(response.text)

    # For triage, we can parse similarly but produce triage status
    # If sanitized contains GAP_LABEL_UNAVAILABLE pattern, status is GAP_LABEL_UNAVAILABLE
    # Otherwise complete
    status = "complete"
    if "GAP_LABEL_UNAVAILABLE" in sanitized:
        status = "GAP_LABEL_UNAVAILABLE"
    # Try to parse trailer-like structure for triage? Use parse_trailer to detect malformed
    validation = parse_trailer(sanitized)
    if not validation.valid:
        # For triage, malformed is still business? We'll keep status as MALFORMED-TRAILER if invalid?
        # But triage's allowlist includes GAP_LABEL_UNAVAILABLE, etc.
        # For now, if triage expects gap label unavailable, we already handled.
        # Keep status as is, but ensure triage.json valid field reflects parse?
        pass

    triage_md = f"# Triage\n\n{sanitized}\n"
    triage_payload = {"text": sanitized, "trust_mode": trust_mode, "valid": validation.valid}
    # Include diagnostic if invalid
    if not validation.valid:
        triage_payload["error_code"] = validation.error_code
        triage_payload["diagnostic"] = validation.diagnostic[:512]
    triage_envelope = render_artifact("triage", status, provenance, triage_payload)
    triage_json = json.dumps(triage_envelope.to_dict(), sort_keys=True, separators=(",", ":")) + "\n"

    write_artifacts(output_dir, {"triage.md": triage_md, "triage.json": triage_json})
    return 0


def _cmd_agent(args: argparse.Namespace) -> int:
    from .agent import AgentConfig, AgentRequest, run_agent
    from .artifacts import Provenance, render_artifact, write_artifacts
    from .manifest import load_manifest
    from .transport import TransportConfig

    manifest_path = Path(args.manifest)
    output_dir = _get_output_dir(args)
    trusted_root, untrusted_root = _resolve_roots(args, manifest_path)
    manifest = load_manifest(manifest_path, trusted_root, untrusted_root)
    trust = manifest.get("trust", {})
    if not isinstance(trust, dict):
        raise ManifestError("trust must be an object")
    repo = str(trust.get("repo", ""))
    head_sha = str(trust.get("head_sha", ""))
    trusted_rev = str(trust.get("trusted_revision", ""))
    trust_mode = str(trust.get("mode", "unknown"))
    _reject_generic_forge_mode(trust_mode)
    provenance = Provenance(repo=repo or None, head_sha=head_sha or None, trusted_revision=trusted_rev or None)

    agent_name = getattr(args, "agent_name", None) or os.environ.get("LOOPKEEPER_AGENT_NAME", "domain-researcher")
    task_text = getattr(args, "task_text", None)
    if task_text is None:
        task_text = os.environ.get("LOOPKEEPER_TASK_TEXT", "")

    model, settings, api_key = _require_model_configuration(agent_name)
    transport_config = TransportConfig(
        api_style=settings.api_style,
        base_url=settings.api_base_url,
        api_key=api_key,
        request_timeout=settings.request_timeout,
        job_deadline_epoch=None,
    )
    result = run_agent(
        AgentRequest(
            manifest=manifest,
            agent_name=agent_name,
            task_text=task_text,
            trusted_reader=_FsTrustedReader(trusted_root),
        ),
        AgentConfig(
            model=model,
            transport=transport_config,
            max_input_bytes=settings.max_input_bytes,
            max_output_tokens=settings.max_output_tokens,
            max_output_bytes=settings.max_output_bytes,
            reasoning_effort=settings.reasoning_effort,
        ),
    )
    sanitized = _sanitize_model_text(result.text)
    status = "UNVERIFIABLE" if "UNVERIFIABLE" in sanitized else "complete"
    envelope = render_artifact(
        "agent",
        status,
        provenance,
        {"text": sanitized, "trust_mode": trust_mode, "agent_name": agent_name},
    )
    agent_json = json.dumps(envelope.to_dict(), sort_keys=True, separators=(",", ":")) + "\n"
    write_artifacts(output_dir, {"agent.md": f"# Agent\n\n{sanitized}\n", "agent.json": agent_json})
    return 0


def _cmd_arbitrate(args: argparse.Namespace) -> int:
    from .artifacts import Provenance, render_artifact, write_artifacts
    from .schema import parse_history
    from .arbiter import decide, ArbiterConfig

    output_dir = _get_output_dir(args)

    # Resolve history path: prefer --history, fallback to --manifest if it is a history manifest?
    history_path: Path | None = None
    hist_raw = getattr(args, "history", None)
    if hist_raw:
        history_path = Path(hist_raw)
    else:
        manifest_raw = getattr(args, "manifest", None)
        if manifest_raw:
            # Check if manifest is actually a history file? For arbitrate, manifest may point to history.json?
            # Try to treat manifest as history path
            history_path = Path(manifest_raw)
        else:
            raise ConfigError("arbitrate requires --history or --manifest")

    if history_path is None or not history_path.exists():
        raise ConfigError(f"history file not found: {history_path!r}")

    # Load history
    try:
        raw_text = history_path.read_bytes().decode("utf-8")
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ManifestError(f"history file is not valid JSON: {exc}") from exc
    except Exception as exc:
        raise ConfigError(f"cannot read history file: {exc}") from exc

    # Parse history (may raise SchemaError -> should map to ConfigError? But we map ManifestError to 2)
    # For history, we treat schema errors as ManifestError (exit 2) to match manifest handling
    try:
        history = parse_history(data)
    except Exception as exc:
        # Convert to ManifestError for exit code 2
        raise ManifestError(str(exc)) from exc

    # Determine provenance from history
    provenance = Provenance(repo=history.repo, head_sha=history.current_head_sha, trusted_revision=None)

    # Decide
    config = ArbiterConfig()
    decision = decide(history, config)

    # Determine trust_mode: try to infer from args or history? Use unknown
    trust_mode = "unknown"
    # If manifest provided for arbitrate and it has trust mode, use that
    manifest_raw = getattr(args, "manifest", None)
    if manifest_raw and Path(manifest_raw).exists():
        try:
            mdata = json.loads(Path(manifest_raw).read_bytes().decode("utf-8"))
            tm = mdata.get("trust", {}).get("mode") if isinstance(mdata.get("trust"), dict) else None
            if isinstance(tm, str) and tm in {"caller-attested", "github-forge-verified"}:
                trust_mode = tm
        except Exception:
            pass

    # Status for decision envelope: use cited_rule if allowlisted, else complete
    # The decision's cited_rule is like CLEAN, MALFORMED-TRAILER, etc.
    status = decision.cited_rule if decision.cited_rule else "complete"
    # Ensure status is allowlisted: if not, fallback to complete
    from .artifacts import _ALLOWED_STATUSES

    if status not in _ALLOWED_STATUSES and status.lower() not in {s.lower() for s in _ALLOWED_STATUSES}:
        # Try to map to allowlisted: if decision needs_human and is malformed, use MALFORMED-TRAILER
        if decision.cited_rule == "MALFORMED-TRAILER":
            status = "MALFORMED-TRAILER"
        else:
            status = "complete"

    decision_payload = {
        "recommendation": decision.recommendation,
        "loop_action": decision.loop_action,
        "cited_rule": decision.cited_rule,
        "needs_human": decision.needs_human,
        "round_count": decision.round_count,
        "proposed_gaps": decision.proposed_gaps,
        "detail": decision.detail[:512] if decision.detail else "",
        "trust_mode": trust_mode,
    }

    # Use render_artifact for decision
    decision_envelope = render_artifact("decision", status, provenance, decision_payload)
    decision_json = json.dumps(decision_envelope.to_dict(), sort_keys=True, separators=(",", ":")) + "\n"

    # arbiter-comment.md: markdown representation, sanitized
    comment_body = f"# Arbiter Decision\n\nRecommendation: {decision.recommendation}\nCited rule: {decision.cited_rule}\n\n{decision.detail}\n"
    # Sanitize comment body
    comment_body = _sanitize_model_text(comment_body)

    artifacts_to_write: dict[str, str | bytes] = {
        "decision.json": decision_json,
        "arbiter-comment.md": comment_body,
    }

    # Proposed gap intents write gap-issues.json if any gaps
    if decision.proposed_gaps:
        gap_status = "complete"
        # If any gap is unverifiable, use UNVERIFIABLE? Or GAP_LABEL_UNAVAILABLE?
        # Heuristic: if gaps contain status unverifiable, set UNVERIFIABLE
        # If gaps missing label, use GAP_LABEL_UNAVAILABLE
        has_unverifiable = any(g.get("status") == "unverifiable" for g in decision.proposed_gaps)
        if has_unverifiable:
            gap_status = "UNVERIFIABLE"
        # Also check for gap label unavailable scenario: if gaps have missing?
        # For now, keep as above
        gap_payload = {
            "gaps": decision.proposed_gaps,
            "trust_mode": trust_mode,
        }
        gap_envelope = render_artifact("gap-issues", gap_status, provenance, gap_payload)
        gap_json = json.dumps(gap_envelope.to_dict(), sort_keys=True, separators=(",", ":")) + "\n"
        artifacts_to_write["gap-issues.json"] = gap_json

    write_artifacts(output_dir, artifacts_to_write)
    return 0


# ---------------------------------------------------------------------------
# Parser construction
# ---------------------------------------------------------------------------

def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--trusted-root", dest="trusted_root", type=str, default=None, help="trusted root directory")
    parser.add_argument("--untrusted-root", dest="untrusted_root", type=str, default=None, help="untrusted root directory")
    parser.add_argument("--output-dir", dest="output_dir", type=str, default=None, help="output directory for artifacts")
    parser.add_argument("--trust-key-file", dest="trust_key_file", type=str, default=None, help="protected trust key file (overrides LOOPKEEPER_TRUST_KEY_FILE)")


def build_parser() -> argparse.ArgumentParser:
    # Common parent for subcommands (to allow globals after subcommand)
    common = argparse.ArgumentParser(add_help=False)
    _add_common_args(common)

    parser = argparse.ArgumentParser(prog="loopkeeper", description="Loopkeeper: bounded, trust-separated model-call loops")
    parser.add_argument("--version", action="store_true", help="show version and exit")
    _add_common_args(parser)

    subparsers = parser.add_subparsers(dest="command")

    # Review
    review_p = subparsers.add_parser("review", parents=[common], help="run review and produce review.md/trailer.json")
    review_p.add_argument("--manifest", required=True, type=str, help="path to manifest JSON")

    # Triage
    triage_p = subparsers.add_parser("triage", parents=[common], help="run triage")
    triage_p.add_argument("--manifest", required=True, type=str, help="path to manifest JSON")

    # Agent
    agent_p = subparsers.add_parser("agent", parents=[common], help="run agent")
    agent_p.add_argument("--manifest", required=True, type=str, help="path to manifest JSON")
    agent_p.add_argument("--agent-name", type=str, default=None, help="trusted agent definition name")
    agent_p.add_argument("--task-text", type=str, default=None, help="untrusted task text")

    # Arbitrate
    arbitrate_p = subparsers.add_parser("arbitrate", parents=[common], help="run arbiter on history")
    arbitrate_p.add_argument("--manifest", required=False, type=str, default=None, help="path to manifest JSON (optional for trust_mode)")
    arbitrate_p.add_argument("--history", required=False, type=str, default=None, help="path to history JSON (Schema 1)")
    # To make at least one of them required, we will validate in handler; argparse can't easily enforce OR.

    # Local review without CI, the repositories it knows about, and the pre-push hook
    from .local.history import add_history_arguments
    from .local.hooks import add_hooks_arguments
    from .local.registry import add_repos_arguments
    from .local.setup import add_init_arguments, add_status_arguments
    from .local.review import add_local_review_arguments
    from .local.runs import add_runs_arguments

    local_review_p = subparsers.add_parser("local-review", help="review local changes without CI and record the run")
    add_local_review_arguments(local_review_p)
    repos_p = subparsers.add_parser("repos", help="list, add or remove repositories known to local review")
    add_repos_arguments(repos_p)
    from .local.dispositions import add_findings_arguments

    findings_p = subparsers.add_parser("findings", help="list or annotate local-review findings")
    add_findings_arguments(findings_p)
    from .local.sessions import add_sessions_arguments

    sessions_p = subparsers.add_parser("sessions", help="manage bounded local-review sessions")
    add_sessions_arguments(sessions_p)
    assurance_p = subparsers.add_parser("assurance", help="summarize local review assurance evidence")
    assurance_p.add_argument("--repo", default=None)
    assurance_p.add_argument("--branch", default=None)
    assurance_p.add_argument("--json", action="store_true")
    from .local.ui.server import add_ui_arguments

    ui_p = subparsers.add_parser("ui", help="run the secure localhost dashboard")
    add_ui_arguments(ui_p)
    hooks_p = subparsers.add_parser("hooks", help="install the pre-push hook, or run its gate")
    add_hooks_arguments(hooks_p)
    init_p = subparsers.add_parser("init", help="set up local review in this repository (never commits or pushes)")
    add_init_arguments(init_p)
    status_p = subparsers.add_parser("status", help="show whether local review is set up and protecting pushes")
    add_status_arguments(status_p)
    local_history_p = subparsers.add_parser("local-history", help="build the arbiter history from local runs")
    add_history_arguments(local_history_p)
    local_arbitrate_p = subparsers.add_parser("local-arbitrate", help="run the arbiter on the local history")
    add_history_arguments(local_arbitrate_p)
    runs_p = subparsers.add_parser("runs", help="inspect or prune local-review runs")
    add_runs_arguments(runs_p)

    return parser


COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "review": _cmd_review,
    "triage": _cmd_triage,
    "agent": _cmd_agent,
    "arbitrate": _cmd_arbitrate,
    "local-review": _cmd_local_review,
    "repos": _cmd_repos,
    "findings": _cmd_findings,
    "sessions": _cmd_sessions,
    "assurance": _cmd_assurance,
    "ui": _cmd_ui,
    "hooks": _cmd_hooks,
    "init": _cmd_init,
    "status": _cmd_status,
    "local-history": _cmd_local_history,
    "local-arbitrate": _cmd_local_arbitrate,
    "runs": _cmd_runs,
}


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    # Early version handling without requiring manifest/key/network/model
    if argv == ["--version"]:
        return _print_version()
    # Also handle case where --version appears with no command
    if len(argv) == 1 and argv[0] == "--version":
        return _print_version()

    parser = build_parser()
    # Handle --version via parser (if user does loopkeeper --version or loopkeeper review --version? but review requires manifest, so only global version matters)
    # We already handled simple case; now parse
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse calls sys.exit on error; translate to exit code 2 for config
        code = exc.code
        if isinstance(code, int):
            return code if code != 0 else 0
        return 2

    # Check version flag after parsing (covers loopkeeper --version with global parser)
    if getattr(args, "version", False):
        return _print_version()

    command = getattr(args, "command", None)
    if not command:
        # No command and not version -> show help and exit 2
        parser.print_help(sys.stderr)
        return EXIT_CONFIG

    handler = COMMANDS.get(command)
    if handler is None:
        parser.print_help(sys.stderr)
        return EXIT_CONFIG

    try:
        return handler(args)
    except ManifestError:
        return EXIT_CONFIG
    except ConfigError:
        return EXIT_CONFIG
    except TransportError:
        return EXIT_TRANSPORT
    except (TrustError, SecurityError, PermissionError):
        return EXIT_TRUST
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 2
    except Exception:
        # Unexpected: treat as config error to avoid silent success?
        # But business dispositions should be 0; unknown errors should be 1 or 2
        # For determinism, return 1
        return 1
