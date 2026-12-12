"""Bounded operational sessions never become merge authority."""

from __future__ import annotations

import json
import os
import stat

import pytest

from loopkeeper.cli import main
from loopkeeper.errors import ConfigError
from loopkeeper.local.registry import resolve_repo

def _state(home, tmp_path):
    state = tmp_path / "state"
    os.environ["LOOPKEEPER_STATE_DIR"] = str(state)
    return state


def test_session_limits_use_arbiter_thresholds_and_validate():
    from loopkeeper.local.sessions import SessionLimits

    limits = SessionLimits()
    assert (limits.soft_gate, limits.hard_cap, limits.stuck_p1_rounds, limits.unverifiable_rounds) == (5, 10, 5, 5)
    with pytest.raises(ConfigError, match="hard_cap"):
        SessionLimits(soft_gate=10, hard_cap=5)


def test_start_session_writes_private_atomic_state(repo, isolated_env, tmp_path):
    from loopkeeper.local.sessions import start_session

    state = _state(isolated_env, tmp_path)
    session = start_session(state, resolve_repo(repo), "feature", "a" * 40)
    path = state / "repos" / session.repo_id / "sessions" / session.session_id / "session.json"
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text(encoding="utf-8"))["schema"] == 1


def test_session_evaluation_pauses_and_stops_at_bounded_thresholds():
    from loopkeeper.local.sessions import Session, SessionDecision, SessionLimits, evaluate_session

    limits = SessionLimits()
    base = dict(
        schema=1,
        session_id="20261212T000000000000Z-aaaaaaaa",
        repo_id="0123456789abcdef",
        slug="local/repo",
        branch="feature",
        head_sha="a" * 40,
        limits=limits,
        state="running",
        round_count=0,
        open_p1_streak=0,
        unverifiable_streak=0,
        cancel_requested=False,
        created_at="2026-12-12T00:00:00Z",
        updated_at="2026-12-12T00:00:00Z",
    )
    assert evaluate_session(Session(**{**base, "round_count": 5}), None) == SessionDecision("paused", "await-human", "soft-gate")
    assert evaluate_session(Session(**{**base, "round_count": 10}), None) == SessionDecision("needs-human", "stop", "hard-cap")
    assert evaluate_session(Session(**{**base, "open_p1_streak": 5}), None).reason == "stuck-p1"
    assert evaluate_session(Session(**{**base, "unverifiable_streak": 5}), None).reason == "unverifiable-rounds"
    assert evaluate_session(Session(**{**base, "cancel_requested": True}), None) == SessionDecision("cancelled", "stop", "cancelled")


def test_session_events_are_monotonic_and_cancel_is_durable(repo, isolated_env, tmp_path):
    from loopkeeper.local.sessions import append_round, cancel_session, load_session, start_session

    state = _state(isolated_env, tmp_path)
    session = start_session(state, resolve_repo(repo), "feature", "a" * 40)
    append_round(state, session.repo_id, session.session_id, open_p1=True, unverifiable=False)
    append_round(state, session.repo_id, session.session_id, open_p1=True, unverifiable=True)
    cancelled = cancel_session(state, session.repo_id, session.session_id)
    assert cancelled.state == "cancelled"
    loaded = load_session(state, session.repo_id, session.session_id)
    assert loaded.round_count == 2 and loaded.open_p1_streak == 2 and loaded.unverifiable_streak == 1
    events = sorted((state / "repos" / session.repo_id / "sessions" / session.session_id / "events").glob("*.json"))
    assert [json.loads(path.read_text(encoding="utf-8"))["sequence"] for path in events] == [1, 2, 3]


def test_session_recovers_event_when_snapshot_write_fails(repo, isolated_env, tmp_path, monkeypatch):
    from loopkeeper.local import sessions
    from loopkeeper.local.sessions import append_round, load_session, start_session

    state = _state(isolated_env, tmp_path)
    session = start_session(state, resolve_repo(repo), "feature", "a" * 40)

    def fail_snapshot(_state, _session):
        raise OSError("simulated snapshot failure")

    monkeypatch.setattr(sessions, "_save_session", fail_snapshot)
    with pytest.raises(OSError, match="snapshot failure"):
        append_round(state, session.repo_id, session.session_id, open_p1=True, unverifiable=False)

    recovered = load_session(state, session.repo_id, session.session_id)
    assert recovered.round_count == 1
    assert recovered.open_p1_streak == 1


def test_sessions_cli_start_list_show_cancel(repo, isolated_env, tmp_path, capsys):
    _state(isolated_env, tmp_path)
    assert main(["sessions", "start", "--repo", str(repo), "--branch", "feature", "--head", "HEAD", "--json"]) == 0
    session = json.loads(capsys.readouterr().out)
    session_id = session["session_id"]
    assert main(["sessions", "list", "--repo", str(repo), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["session_id"] == session_id
    assert main(["sessions", "show", "--repo", str(repo), "--session", session_id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "running"
    assert main(["sessions", "cancel", "--repo", str(repo), "--session", session_id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "cancelled"
