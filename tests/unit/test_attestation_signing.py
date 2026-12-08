"""sign_caller_attestation produces records AttestationVerifier accepts."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import pytest

from loopkeeper.attestation import AttestationVerifier, sign_caller_attestation
from loopkeeper.errors import TrustError

SECRET = bytes(range(32))


def _manifest() -> dict:
    return {
        "manifest": 1,
        "kind": "review",
        "trust": {"mode": "caller-attested", "repo": "owner/name", "head_sha": "a" * 40, "trusted_revision": "b" * 40},
        "trusted": {"policy": "review-policy.md", "contract": None, "context_files": []},
        "untrusted": {"metadata": "metadata.json", "diff": "diff.patch"},
        "limits": {"max_input_bytes": 120000, "max_output_bytes": 50000},
    }


def _key_file(tmp_path: Path) -> Path:
    path = tmp_path / "keys.json"
    path.write_text(json.dumps({"schema": 1, "keys": {"k1": base64.b64encode(SECRET).decode()}}), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def test_signed_manifest_verifies(tmp_path):
    signed = sign_caller_attestation(_manifest(), "k1", SECRET)
    record = signed["trust"]["verification"]["record"]
    AttestationVerifier().verify(record, signed, _key_file(tmp_path))
    assert record["key_id"] == "k1" and len(record["signature"]) == 64


def test_input_manifest_is_not_mutated():
    original = _manifest()
    sign_caller_attestation(original, "k1", SECRET)
    assert "verification" not in original["trust"]


def test_resigning_replaces_existing_verification(tmp_path):
    first = sign_caller_attestation(_manifest(), "k1", SECRET)
    first["limits"]["max_output_bytes"] = 40000
    second = sign_caller_attestation(first, "k1", SECRET)
    AttestationVerifier().verify(second["trust"]["verification"]["record"], second, _key_file(tmp_path))


def test_tampered_manifest_fails_verification(tmp_path):
    signed = sign_caller_attestation(_manifest(), "k1", SECRET)
    signed["limits"]["max_output_bytes"] = 999999
    with pytest.raises(TrustError):
        AttestationVerifier().verify(signed["trust"]["verification"]["record"], signed, _key_file(tmp_path))


@pytest.mark.parametrize("secret", [b"short", b""])
def test_short_secret_is_refused(secret):
    with pytest.raises(TrustError):
        sign_caller_attestation(_manifest(), "k1", secret)


def test_missing_trust_field_is_refused():
    manifest = _manifest()
    del manifest["trust"]["head_sha"]
    with pytest.raises(TrustError):
        sign_caller_attestation(manifest, "k1", SECRET)
