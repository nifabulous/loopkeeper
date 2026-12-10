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
        ('{"sev":"P1"}\n', "without an id"),
        ('{"id":7}\n', "without an id"),
        ("[1, 2]\n", "without an id"),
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
