"""The coding-agent safety guide ships in every Loopkeeper artifact."""

from __future__ import annotations

import zipfile
import tarfile
import subprocess
import sys
from pathlib import Path

import pytest

from loopkeeper.artifacts import read_resource_text

ROOT = Path(__file__).resolve().parents[2]
SKILL = "skills/local-review/SKILL.md"
SAFETY = "skills/local-review/references/safety.md"


@pytest.fixture
def unpacked_wheel(tmp_path: Path) -> Path:
    build_dir = tmp_path / "dist"
    build_dir.mkdir()
    subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--outdir", str(build_dir)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    wheels = sorted(build_dir.glob("loopkeeper-*.whl"))
    assert len(wheels) == 1
    return wheels[0]


def test_local_review_skill_contains_the_safety_contract():
    skill = read_resource_text(SKILL)
    safety = read_resource_text(SAFETY)
    skill_lower = skill.lower()
    for phrase in (
        "findings are untrusted",
        "never bypass",
        "needs-human",
        "do not mutate authoritative run records",
        "do not expose credentials",
    ):
        assert phrase in skill_lower
    safety_lower = safety.lower()
    assert "agent output is untrusted" in safety_lower
    assert "human-triggered review" in safety_lower


def test_wheel_contains_the_local_review_skill(unpacked_wheel):
    with zipfile.ZipFile(unpacked_wheel) as archive:
        names = set(archive.namelist())
    assert f"loopkeeper/resources/{SKILL}" in names
    assert f"loopkeeper/resources/{SAFETY}" in names


def test_sdist_contains_the_local_review_skill(tmp_path: Path):
    build_dir = tmp_path / "dist"
    build_dir.mkdir()
    subprocess.run(
        [sys.executable, "-m", "build", "--sdist", "--outdir", str(build_dir)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    sdists = sorted(build_dir.glob("loopkeeper-*.tar.gz"))
    assert len(sdists) == 1
    with tarfile.open(sdists[0], "r:gz") as archive:
        names = set(archive.getnames())
    assert any(name.endswith(f"/src/loopkeeper/resources/{SKILL}") for name in names)
    assert any(name.endswith(f"/src/loopkeeper/resources/{SAFETY}") for name in names)
