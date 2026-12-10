"""`loopkeeper review` and `triage` act on the prompt's coverage report (PRD 3.1 FR-02)."""

from __future__ import annotations

from pathlib import Path

import pytest

from loopkeeper import prompt as prompt_mod
from loopkeeper.cli import main as cli_main
from loopkeeper.transport import ModelResponse

from .helpers import fixture_manifest, sign_manifest

POLICY_WITH_A_LONG_SECTION = (
    "# Consumer Review Policy\n"
    "## Categories\n- functional\n- security\n"
    "## Severity\n" + "x" * 60_000 + "\n"
    "## Lifecycle\nCUSTOM LIFECYCLE\n"
    "## Data handling\nCUSTOM DATA\n"
)
OPEN_FINDING = '{"cat":"security","file":"app.py","id":"unsafe-print","sev":"P1"}'


def _no_model(request, config, opener=None):
    raise AssertionError("the model must not be asked")


def _recording_model(captured: dict):
    def model(request, config, opener=None):
        captured["instructions"] = request.instructions
        captured["input"] = request.input_text
        return ModelResponse(text="bounded result", raw_bytes=b"bounded", truncated=False, request_id="integration")

    return model


@pytest.mark.parametrize("kind, command", [("review-invalid", "review"), ("triage", "triage")])
def test_a_policy_section_over_the_prompt_limit_stops_the_command_before_the_model(
    tmp_path: Path, monkeypatch, capsys, kind, command
):
    manifest_path = sign_manifest(tmp_path, fixture_manifest(kind))
    (tmp_path / "trusted" / "policy.md").write_text(POLICY_WITH_A_LONG_SECTION, encoding="utf-8")
    monkeypatch.setattr("loopkeeper.transport.request_model", _no_model)
    assert cli_main([command, "--manifest", str(manifest_path), "--output-dir", str(tmp_path / "out")]) == 2
    assert not (tmp_path / "out").exists() or not any((tmp_path / "out").iterdir())


def test_a_policy_section_inside_the_prompt_limit_still_runs(tmp_path: Path, monkeypatch):
    manifest_path = sign_manifest(tmp_path, fixture_manifest("review-invalid"))
    (tmp_path / "trusted" / "policy.md").write_text(
        POLICY_WITH_A_LONG_SECTION.replace("x" * 60_000, "x" * 49_000), encoding="utf-8"
    )
    captured: dict = {}
    monkeypatch.setattr("loopkeeper.transport.request_model", _recording_model(captured))
    assert cli_main(["review", "--manifest", str(manifest_path), "--output-dir", str(tmp_path / "out")]) == 0
    assert "x" * 49_000 in captured["instructions"]


def _manifest_with_open_findings(tmp_path: Path, lines: str) -> Path:
    manifest = fixture_manifest("review-invalid")
    manifest["untrusted"]["open_findings"] = "open.jsonl"
    (tmp_path / "untrusted").mkdir(parents=True, exist_ok=True)
    (tmp_path / "untrusted" / "open.jsonl").write_text(lines, encoding="utf-8")
    return sign_manifest(tmp_path, manifest)


def test_declared_open_findings_reach_the_model_with_the_trusted_note(tmp_path: Path, monkeypatch):
    manifest_path = _manifest_with_open_findings(tmp_path, OPEN_FINDING + "\n")
    captured: dict = {}
    monkeypatch.setattr("loopkeeper.transport.request_model", _recording_model(captured))
    assert cli_main(["review", "--manifest", str(manifest_path), "--output-dir", str(tmp_path / "out")]) == 0
    assert OPEN_FINDING in captured["input"] and "<<<UNTRUSTED_DATA open-findings>>>" in captured["input"]
    assert prompt_mod.OPEN_FINDINGS_NOTE in captured["instructions"]


def test_open_findings_that_do_not_fit_stop_the_command_before_the_model(tmp_path: Path, monkeypatch):
    manifest_path = _manifest_with_open_findings(tmp_path, OPEN_FINDING + "\n")
    monkeypatch.setattr(prompt_mod, "MAX_OPEN_FINDINGS_BYTES", 40)
    monkeypatch.setattr("loopkeeper.transport.request_model", _no_model)
    assert cli_main(["review", "--manifest", str(manifest_path), "--output-dir", str(tmp_path / "out")]) == 2


def test_a_declared_open_findings_file_with_a_bad_line_stops_the_command(tmp_path: Path, monkeypatch):
    manifest_path = _manifest_with_open_findings(tmp_path, "not json\n")
    monkeypatch.setattr("loopkeeper.transport.request_model", _no_model)
    assert cli_main(["review", "--manifest", str(manifest_path), "--output-dir", str(tmp_path / "out")]) == 2


def test_a_manifest_without_open_findings_sends_no_block(tmp_path: Path, monkeypatch):
    manifest_path = sign_manifest(tmp_path, fixture_manifest("review-invalid"))
    captured: dict = {}
    monkeypatch.setattr("loopkeeper.transport.request_model", _recording_model(captured))
    assert cli_main(["review", "--manifest", str(manifest_path), "--output-dir", str(tmp_path / "out")]) == 0
    assert "open-findings" not in captured["input"] and "open-findings" not in captured["instructions"]
