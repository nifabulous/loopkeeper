"""The open-findings file a manifest may declare (`untrusted.open_findings`)."""

from __future__ import annotations

import pytest

from loopkeeper.cli import _read_open_findings
from loopkeeper.errors import ConfigError

LINE = '{"cat":"security","file":"app.py","id":"unsafe-print","sev":"P1"}'


def test_a_manifest_without_the_entry_has_no_open_findings(tmp_path):
    assert _read_open_findings(tmp_path, {"metadata": "m.json", "diff": "d.patch"}) is None


def test_each_line_becomes_a_finding_with_its_id(tmp_path):
    (tmp_path / "open.jsonl").write_text(LINE + "\n\n" + LINE.replace("unsafe-print", "second") + "\n", encoding="utf-8")
    findings = _read_open_findings(tmp_path, {"open_findings": "open.jsonl"})
    assert [f.id for f in findings] == ["unsafe-print", "second"]
    assert findings[0].line == LINE


def test_an_empty_file_has_no_open_findings(tmp_path):
    (tmp_path / "open.jsonl").write_text("\n", encoding="utf-8")
    assert _read_open_findings(tmp_path, {"open_findings": "open.jsonl"}) is None


@pytest.mark.parametrize(
    "content, message",
    [
        ("not json\n", "not JSON"),
        ('{"sev":"P1"}\n', "text id"),
        ('{"id":7}\n', "text id"),
        ("[1, 2]\n", "text id"),
    ],
)
def test_a_bad_line_is_a_configuration_error(tmp_path, content, message):
    (tmp_path / "open.jsonl").write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        _read_open_findings(tmp_path, {"open_findings": "open.jsonl"})


def test_a_declared_file_that_is_missing_is_a_configuration_error(tmp_path):
    with pytest.raises(ConfigError, match="unreadable"):
        _read_open_findings(tmp_path, {"open_findings": "gone.jsonl"})


@pytest.mark.parametrize("value", ["", 7, ["open.jsonl"]])
def test_a_malformed_entry_is_a_configuration_error(tmp_path, value):
    with pytest.raises(ConfigError, match="must be a file name"):
        _read_open_findings(tmp_path, {"open_findings": value})


def _line(**changes) -> str:
    import json

    record = {"cat": "security", "file": "app.py", "id": "unsafe-print", "sev": "P1"}
    record.update(changes)
    return json.dumps({key: value for key, value in record.items() if value is not None}) + "\n"


@pytest.mark.parametrize(
    "content, message",
    [
        (_line(extra="field"), "unexpected field"),
        (_line(sev="P9"), "sev"),
        (_line(sev=None), "missing"),
        (_line(file=None), "missing"),
        (_line(cat=""), "cat"),
        (_line(id="x" * 65), "id"),
        (_line(file="f" * 257), "file"),
        (_line(note=7), "note"),
        (_line(note="n" * 301), "note"),
        ('{"cat":"security","file":"caf\u00e9.py","id":"a","sev":"P1"}\n', "ASCII"),
    ],
)
def test_a_line_that_is_not_a_compact_finding_is_a_configuration_error(tmp_path, content, message):
    (tmp_path / "open.jsonl").write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        _read_open_findings(tmp_path, {"open_findings": "open.jsonl"})


def test_a_compact_finding_with_a_note_is_accepted(tmp_path):
    (tmp_path / "open.jsonl").write_text(_line(note="n" * 300), encoding="utf-8")
    assert [f.id for f in _read_open_findings(tmp_path, {"open_findings": "open.jsonl"})] == ["unsafe-print"]
