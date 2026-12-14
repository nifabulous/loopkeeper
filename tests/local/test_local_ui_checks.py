"""Hosted check status presentation stays truthful across provider outcomes."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).parents[2] / "src" / "loopkeeper" / "resources" / "ui"


def test_hosted_check_presentation_maps_success_failure_warning_and_unknown():
    script = """
const {hostedCheckPresentation} = require(process.argv[1]);
const statuses = ['SUCCESS', 'FAILURE', 'IN_PROGRESS', 'provider-future-state'];
process.stdout.write(JSON.stringify(statuses.map(hostedCheckPresentation)));
"""
    result = subprocess.run(
        ["node", "-e", script, str(ROOT / "checks.js")],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(result.stdout) == [
        {"className": "pill-ok", "symbol": "✓"},
        {"className": "pill-bad", "symbol": "!"},
        {"className": "pill-warn", "symbol": "◷"},
        {"className": "pill-neutral", "symbol": "?"},
    ]
