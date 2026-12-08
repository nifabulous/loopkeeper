"""summarize_trailer: counts, P0 normalization, invalid trailers."""

from __future__ import annotations

from loopkeeper.review_output import summarize_trailer


def _review(findings: str, verdict: str = "COMMENT") -> str:
    return f'# Review\n\nprose\n\n<!-- loopkeeper-verdict: {{"schema":2,"verdict":"{verdict}","findings":[{findings}]}} -->\n'


def _finding(sev: str, state: str, fid: str) -> str:
    evidence = ',"evidence":{"files":["app/a.py"],"verification":"line removed"}' if state == "RESOLVED" else ""
    return f'{{"sev":"{sev}","state":"{state}","file":"app/a.py","cat":"functional","id":"{fid}"{evidence}}}'


def test_counts_match_js_reference_for_mixed_findings():
    text = _review(",".join([_finding("P1", "NEW", "a"), _finding("P2", "OPEN", "b"), _finding("P1", "RESOLVED", "c")]))
    summary = summarize_trailer(text)
    assert summary["valid"] is True
    assert summary["verdict"] == "COMMENT"
    assert summary["counts"] == {"p1": 2, "p2": 1, "p3": 0, "newOrOpen": 2, "resolved": 1}
    assert [f["id"] for f in summary["findings"]] == ["a", "b", "c"]


def test_single_p3_matches_js_reference():
    summary = summarize_trailer(_review(_finding("P3", "NEW", "a")))
    assert summary["counts"] == {"p1": 0, "p2": 0, "p3": 1, "newOrOpen": 1, "resolved": 0}


def test_p0_counts_as_p1():
    summary = summarize_trailer(_review(_finding("P0", "NEW", "a")))
    assert summary["counts"]["p1"] == 1
    assert summary["findings"][0]["sev"] == "P1"  # parse_trailer normalizes P0 to P1


def test_resolved_without_evidence_is_invalid():
    text = '<!-- loopkeeper-verdict: {"schema":2,"verdict":"COMMENT","findings":[' + (
        '{"sev":"P1","state":"RESOLVED","file":"app/a.py","cat":"functional","id":"a"}]} -->'
    )
    assert summarize_trailer(text)["valid"] is False


def test_missing_trailer_is_invalid_unknown():
    summary = summarize_trailer("# Review\n\nno trailer here\n")
    assert summary == {
        "valid": False,
        "verdict": "UNKNOWN",
        "findings": [],
        "counts": {"p1": 0, "p2": 0, "p3": 0, "newOrOpen": 0, "resolved": 0},
    }
