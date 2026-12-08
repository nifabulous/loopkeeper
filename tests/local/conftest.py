"""Fixtures for local-review tests: isolated HOME/state, a git repo, a fake model."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from loopkeeper.artifacts import read_resource_text
from loopkeeper.transport import ModelResponse

SECRET_API_KEY = "sk-test-secret-value-0123456789"

P2_REVIEW = (
    "Found one issue.\n\n"
    '<!-- loopkeeper-verdict: {"schema":2,"verdict":"BLOCK","findings":['
    '{"sev":"P2","state":"NEW","file":"app.py","cat":"functional","id":"v2-print"}]} -->'
)
P1_REVIEW = (
    "Found a blocker.\n\n"
    '<!-- loopkeeper-verdict: {"schema":2,"verdict":"BLOCK","findings":['
    '{"sev":"P1","state":"NEW","file":"app.py","cat":"security","id":"unsafe-print"}]} -->'
)
CLEAN_REVIEW = 'No issues.\n\n<!-- loopkeeper-verdict: {"schema":2,"verdict":"CLEAN","findings":[]} -->'


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """No developer LOOPKEEPER_*/GIT_* settings leak in; HOME is a temp dir."""
    for key in list(os.environ):
        if key.startswith(("LOOPKEEPER_", "GIT_")):
            monkeypatch.delenv(key)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Loopkeeper Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")
    return home


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """main has policy, context list and docs; branch `feature` changes app.py."""
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "--initial-branch=main")
    codex = root / ".github" / "codex"
    codex.mkdir(parents=True)
    (codex / "review-policy.md").write_text(read_resource_text("local/review-policy.md"), encoding="utf-8")
    (codex / "context-files.txt").write_text("# context\ndocs/arch.md\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "arch.md").write_text("architecture notes\n", encoding="utf-8")
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-m", "base")
    git(root, "checkout", "-b", "feature")
    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    git(root, "commit", "-am", "change app")
    return root


@pytest.fixture
def fake_model(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Replace the transport; set `.text` to change the review, `.error` to raise."""
    ns = SimpleNamespace(calls=[], text=P2_REVIEW, error=None)

    def _fake(request, config, opener=None):
        ns.calls.append(SimpleNamespace(request=request, config=config))
        if ns.error is not None:
            raise ns.error
        return ModelResponse(text=ns.text, raw_bytes=b"raw", truncated=False, request_id="test")

    monkeypatch.setattr("loopkeeper.transport.request_model", _fake)
    return ns


@pytest.fixture
def model_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOPKEEPER_MODEL", "test-model")
    monkeypatch.setenv("LOOPKEEPER_API_KEY", SECRET_API_KEY)
