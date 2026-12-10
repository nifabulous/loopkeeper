"""The review protocol version moves with the text the model is told (PRD 3.1 FR-03, "prompt version")."""

from __future__ import annotations

import hashlib

from loopkeeper.policy import Policy
from loopkeeper.prompt import REVIEW_PROTOCOL, PreviousFinding, UntrustedArtifacts, render_review_prompt
from loopkeeper.redaction import RedactionResult

# The sha256 of the instructions rendered for the fixed policy below, with and without open findings.
# If this test fails you changed what the model is told. If that can change what a review reports, raise
# REVIEW_PROTOCOL so the pre-push hook stops reusing reviews made under the old text, then update both
# numbers here. If it cannot (a typo), update only the hash.
EXPECTED_PROTOCOL = 1
EXPECTED_INSTRUCTIONS_SHA256 = "58dbaae7b44e31004af893b0f5a5d0e8a35f54dc3ff529e64e72f4feab6ebb39"

POLICY = Policy(
    display_name="Protocol Policy",
    categories=("functional", "security"),
    severity_guidance="P1 blocks.",
    lifecycle_rules="NEW, OPEN, RESOLVED.",
    data_handling="No secrets.",
)


def _instructions(open_findings) -> str:
    artifacts = UntrustedArtifacts(metadata="m", diff="d", previous_review=None, checks=None, open_findings=open_findings)
    return render_review_prompt(POLICY, RedactionResult("safe", ("ACCOUNT",)), artifacts).instructions


def test_the_protocol_version_matches_the_instructions_it_was_set_for():
    text = _instructions(None) + "\n=====\n" + _instructions((PreviousFinding("a", "{}"),))
    assert (REVIEW_PROTOCOL, hashlib.sha256(text.encode("utf-8")).hexdigest()) == (
        EXPECTED_PROTOCOL,
        EXPECTED_INSTRUCTIONS_SHA256,
    )
