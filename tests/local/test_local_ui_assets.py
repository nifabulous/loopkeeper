"""The bundled dashboard shell exposes every read-only screen safely."""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).parents[2] / "src" / "loopkeeper" / "resources" / "ui"


def test_dashboard_shell_contains_supported_screens_and_secure_asset_links():
    index = (ROOT / "index.html").read_text(encoding="utf-8")
    app = (ROOT / "app.js").read_text(encoding="utf-8")
    css = (ROOT / "app.css").read_text(encoding="utf-8")
    checks = (ROOT / "checks.js").read_text(encoding="utf-8")

    assert '<main id="app"' in index
    assert 'id="announcer"' in index
    assert 'aria-live="polite"' in index
    assert 'class="dashboard-layout"' in index
    assert '<link rel="stylesheet" href="/app.css">' in index
    for label in ("Workspace", "Guide"):
        assert label in index
    for route in (
        "/api/v1/workspace",
        "/api/v1/repos/",
        "/setup/apply",
        "/actions/arbitrate",
        "/actions/review",
        "/actions/agent",
        "/actions/triage",
        "/api/v1/jobs/",
        "/api/v1/guide",
    ):
        assert route in app
    assert "capabilities" in app
    assert "method: 'POST'" in app
    assert "waitForJob" in app
    assert "JOB_TRACKING_LIMIT_MS" in app
    assert "Check status" in app
    assert "Recover submission" in app
    assert "request_id" in app
    assert "sessionStorage" in app
    assert "activeJobs" in app
    assert "Job status is not confirmed" in app
    assert "Last recorded gate" in app
    assert "Findings from latest review" in app
    assert "Run researcher" in app
    assert "Run triage" in app
    assert "Copy Claude prompt" in app
    assert "Copy Codex prompt" in app
    assert "Mark finding" in app
    assert "/pulls" in app
    assert "/pulls/" in app
    assert "Pull requests" in app
    assert "Hosted review history" in app
    assert "Hosted review" in app
    assert "hosted-layout" in app
    assert "hosted-check-row" in app
    assert "loopkeeperHostedCheckPresentation" in app
    assert "pill-bad" in checks
    assert 'src="/checks.js"' in index
    assert "Read-only hosted evidence" in app
    assert "Model-backed research and triage" in app
    assert "Dashboard capabilities" in app
    assert "setup-scope" in app
    assert "const hostedTableWrap = element('div', 'table-wrap')" in app
    assert "applyTheme" in app
    assert "AbortController" in app
    assert "Dashboard request timed out" in app
    assert "Branch evidence unavailable" in app
    assert "changes cannot be assessed" in app
    assert "signal-tile" in app
    assert "workspace-changes" in app
    assert "detail-tabs" in app
    assert "finding-workspace" in app
    assert "Copy safe handoff" in app
    assert "change-panel-evidence" in app
    assert "const statusCell = element('td')" in app
    assert "TextEncoder" in app
    assert "UNTRUSTED_FINDING_BASE64" in app
    assert "location.hash" in app
    assert "textContent" in app
    assert "innerHTML" not in app
    assert ":root[data-theme=\"dark\"]" in css
    assert ".dashboard-layout" in css
    assert ".signal-tile" in css
    assert ".data-table" in css
    assert ".finding-workspace" in css
    assert ".detail-tab" in css
    assert 'class="skip-link"' in index
    assert "page-heading" in app
    assert "aria-busy" in app
    assert ".skip-link" in css
    assert "forced-colors" in css
    assert "·" not in app
    assert "unknown" not in app.lower()
    assert "@media" in css
