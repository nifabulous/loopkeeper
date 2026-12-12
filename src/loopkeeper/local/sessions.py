"""Bounded operational review sessions.

Sessions coordinate work around the deterministic arbiter. They are operational
metadata only: the hook and arbiter never read them to authorize a push.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from ..arbiter import ArbiterConfig
from ..errors import ConfigError, TrustError
from .git import run_git
from .locks import metadata_lock
from .paths import atomic_write_text, dump_json, ensure_private_dir, load_json_strict, reject_inside_work_tree, state_dir
from .registry import RepoInfo, resolve_repo

SESSION_SCHEMA = 1
SESSION_STATES = ("running", "paused", "needs-human", "completed", "cancelled", "failed")
SESSION_ID_RE = re.compile(r"^\d{8}T\d{6}(?:\d{6})?Z-[0-9a-f]{8}$")
REPO_ID_RE = re.compile(r"^[0-9a-f]{16}$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
BRANCH_RE = re.compile(r"^[^\x00-\x1f\x7f\s-][^\x00-\x1f\x7f\s]{0,254}$")
SESSION_FIELDS = frozenset(
    {
        "schema",
        "session_id",
        "repo_id",
        "slug",
        "branch",
        "head_sha",
        "limits",
        "state",
        "round_count",
        "open_p1_streak",
        "unverifiable_streak",
        "cancel_requested",
        "created_at",
        "updated_at",
    }
)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_session_id() -> str:
    now = datetime.now(timezone.utc)
    return f"{now.strftime('%Y%m%dT%H%M%S%fZ')}-{secrets.token_hex(4)}"


@dataclass(frozen=True)
class SessionLimits:
    soft_gate: int = ArbiterConfig().soft_gate
    hard_cap: int = ArbiterConfig().hard_cap
    stuck_p1_rounds: int = ArbiterConfig().stuck_p1_rounds
    unverifiable_rounds: int = ArbiterConfig().unverifiable_rounds

    def __post_init__(self) -> None:
        for name in ("soft_gate", "hard_cap", "stuck_p1_rounds", "unverifiable_rounds"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ConfigError(f"session {name} must be a positive integer")
        if self.hard_cap < self.soft_gate:
            raise ConfigError("session hard_cap must be at least soft_gate")

    def to_dict(self) -> dict[str, int]:
        return {
            "soft_gate": self.soft_gate,
            "hard_cap": self.hard_cap,
            "stuck_p1_rounds": self.stuck_p1_rounds,
            "unverifiable_rounds": self.unverifiable_rounds,
        }

    @classmethod
    def from_mapping(cls, value: object) -> "SessionLimits":
        if not isinstance(value, Mapping) or set(value) != {
            "soft_gate",
            "hard_cap",
            "stuck_p1_rounds",
            "unverifiable_rounds",
        }:
            raise ConfigError("session limits are corrupt")
        return cls(**{key: value[key] for key in value})


@dataclass(frozen=True)
class Session:
    schema: int
    session_id: str
    repo_id: str
    slug: str
    branch: str
    head_sha: str
    limits: SessionLimits
    state: str
    round_count: int
    open_p1_streak: int
    unverifiable_streak: int
    cancel_requested: bool
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": self.schema,
            "session_id": self.session_id,
            "repo_id": self.repo_id,
            "slug": self.slug,
            "branch": self.branch,
            "head_sha": self.head_sha,
            "limits": self.limits.to_dict(),
            "state": self.state,
            "round_count": self.round_count,
            "open_p1_streak": self.open_p1_streak,
            "unverifiable_streak": self.unverifiable_streak,
            "cancel_requested": self.cancel_requested,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class SessionEvent:
    sequence: int
    kind: str
    at: str
    detail: str = ""
    state: str = "running"
    round_count: int = 0
    open_p1_streak: int = 0
    unverifiable_streak: int = 0
    cancel_requested: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": SESSION_SCHEMA,
            "sequence": self.sequence,
            "kind": self.kind,
            "at": self.at,
            "detail": self.detail,
            "state": self.state,
            "round_count": self.round_count,
            "open_p1_streak": self.open_p1_streak,
            "unverifiable_streak": self.unverifiable_streak,
            "cancel_requested": self.cancel_requested,
        }


@dataclass(frozen=True)
class SessionDecision:
    state: str
    action: str
    reason: str


def _session_dir(state: Path, repo_id: str, session_id: str) -> Path:
    if not REPO_ID_RE.fullmatch(repo_id):
        raise ConfigError(f"not a repository ID: {repo_id!r}")
    if not SESSION_ID_RE.fullmatch(session_id):
        raise ConfigError(f"not a session ID: {session_id!r}")
    return state / "repos" / repo_id / "sessions" / session_id


def _validate_session(value: object, path: Path) -> Session:
    if not isinstance(value, dict) or set(value) != SESSION_FIELDS:
        raise ConfigError(f"session is corrupt (unexpected fields): {path}")
    if value["schema"] != SESSION_SCHEMA or not SESSION_ID_RE.fullmatch(str(value["session_id"])):
        raise ConfigError(f"session is corrupt (schema or session_id): {path}")
    if not REPO_ID_RE.fullmatch(str(value["repo_id"])) or not isinstance(value["slug"], str):
        raise ConfigError(f"session is corrupt (repository identity): {path}")
    if not isinstance(value["branch"], str) or not BRANCH_RE.fullmatch(value["branch"]):
        raise ConfigError(f"session is corrupt (branch): {path}")
    if not isinstance(value["head_sha"], str) or not SHA_RE.fullmatch(value["head_sha"]):
        raise ConfigError(f"session is corrupt (head_sha): {path}")
    limits = SessionLimits.from_mapping(value["limits"])
    for key in ("round_count", "open_p1_streak", "unverifiable_streak"):
        if not isinstance(value[key], int) or isinstance(value[key], bool) or value[key] < 0:
            raise ConfigError(f"session is corrupt ({key}): {path}")
    if value["state"] not in SESSION_STATES or not isinstance(value["cancel_requested"], bool):
        raise ConfigError(f"session is corrupt (state): {path}")
    for key in ("created_at", "updated_at"):
        if not isinstance(value[key], str) or not value[key].endswith("Z"):
            raise ConfigError(f"session is corrupt ({key}): {path}")
    return Session(
        schema=SESSION_SCHEMA,
        session_id=str(value["session_id"]),
        repo_id=str(value["repo_id"]),
        slug=value["slug"],
        branch=value["branch"],
        head_sha=value["head_sha"],
        limits=limits,
        state=value["state"],
        round_count=value["round_count"],
        open_p1_streak=value["open_p1_streak"],
        unverifiable_streak=value["unverifiable_streak"],
        cancel_requested=value["cancel_requested"],
        created_at=value["created_at"],
        updated_at=value["updated_at"],
    )


def load_session(state: Path, repo_id: str, session_id: str) -> Session:
    directory = _session_dir(state, repo_id, session_id)
    session = _validate_session(load_json_strict(directory / "session.json", "session"), directory / "session.json")
    events = _load_events(directory)
    if not events:
        return session
    latest = events[-1]
    return replace(
        session,
        state=latest.state,
        round_count=latest.round_count,
        open_p1_streak=latest.open_p1_streak,
        unverifiable_streak=latest.unverifiable_streak,
        cancel_requested=latest.cancel_requested,
        updated_at=latest.at,
    )


def _load_events(directory: Path) -> list[SessionEvent]:
    events_dir = directory / "events"
    if not events_dir.exists():
        return []
    if events_dir.is_symlink() or not events_dir.is_dir():
        raise ConfigError(f"session events are corrupt: {events_dir}")
    result: list[SessionEvent] = []
    for path in sorted(events_dir.iterdir()):
        if not path.is_file() or path.is_symlink():
            continue
        raw = load_json_strict(path, "session event")
        required = {
            "schema",
            "sequence",
            "kind",
            "at",
            "detail",
            "state",
            "round_count",
            "open_p1_streak",
            "unverifiable_streak",
            "cancel_requested",
        }
        if not isinstance(raw, dict) or set(raw) != required or raw["schema"] != SESSION_SCHEMA:
            raise ConfigError(f"session event is corrupt: {path}")
        if (
            not isinstance(raw["sequence"], int)
            or raw["sequence"] <= 0
            or not isinstance(raw["kind"], str)
            or raw["state"] not in SESSION_STATES
            or not isinstance(raw["round_count"], int)
            or not isinstance(raw["open_p1_streak"], int)
            or not isinstance(raw["unverifiable_streak"], int)
            or not isinstance(raw["cancel_requested"], bool)
        ):
            raise ConfigError(f"session event is corrupt: {path}")
        result.append(
            SessionEvent(
                sequence=raw["sequence"],
                kind=raw["kind"],
                at=raw["at"],
                detail=raw["detail"],
                state=raw["state"],
                round_count=raw["round_count"],
                open_p1_streak=raw["open_p1_streak"],
                unverifiable_streak=raw["unverifiable_streak"],
                cancel_requested=raw["cancel_requested"],
            )
        )
    expected = list(range(1, len(result) + 1))
    if [event.sequence for event in result] != expected:
        raise ConfigError(f"session events are not contiguous: {events_dir}")
    return result


def list_sessions(state: Path, repo_id: str) -> tuple[Session, ...]:
    if not REPO_ID_RE.fullmatch(repo_id):
        raise ConfigError(f"not a repository ID: {repo_id!r}")
    root = state / "repos" / repo_id / "sessions"
    if not root.is_dir():
        return ()
    values: list[Session] = []
    for child in sorted(root.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        values.append(load_session(state, repo_id, child.name))
    return tuple(values)


def _save_session(state: Path, session: Session) -> None:
    directory = _session_dir(state, session.repo_id, session.session_id)
    atomic_write_text(directory / "session.json", dump_json(session.to_dict()))


def _next_event_sequence(directory: Path) -> int:
    events = directory / "events"
    if not events.is_dir():
        return 1
    sequences = []
    for path in events.iterdir():
        if path.is_file() and path.name.endswith(".json"):
            try:
                sequences.append(int(path.stem))
            except ValueError:
                raise ConfigError(f"session event has an invalid name: {path}") from None
    return max(sequences, default=0) + 1


def _append_event(directory: Path, event: SessionEvent) -> None:
    events = ensure_private_dir(directory / "events")
    atomic_write_text(events / f"{event.sequence:08d}.json", dump_json(event.to_dict()))


def start_session(
    state: Path, repo: RepoInfo, branch: str, head_sha: str, limits: SessionLimits | None = None
) -> Session:
    if not REPO_ID_RE.fullmatch(repo.repo_id):
        raise ConfigError(f"not a repository ID: {repo.repo_id!r}")
    if not isinstance(branch, str) or not BRANCH_RE.fullmatch(branch):
        raise ConfigError(f"invalid session branch: {branch!r}")
    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
        raise ConfigError(f"invalid session head SHA: {head_sha!r}")
    limits = limits or SessionLimits()
    now = utc_now()
    with metadata_lock(state):
        sessions = ensure_private_dir(state / "repos" / repo.repo_id / "sessions")
        for _ in range(100):
            session_id = new_session_id()
            directory = sessions / session_id
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                continue
            session = Session(
                schema=SESSION_SCHEMA,
                session_id=session_id,
                repo_id=repo.repo_id,
                slug=repo.slug,
                branch=branch,
                head_sha=head_sha,
                limits=limits,
                state="running",
                round_count=0,
                open_p1_streak=0,
                unverifiable_streak=0,
                cancel_requested=False,
                created_at=now,
                updated_at=now,
            )
            _save_session(state, session)
            return session
    raise ConfigError(f"could not create a session under {sessions}")


def evaluate_session(session: Session, history: object | None) -> SessionDecision:
    if session.cancel_requested or session.state == "cancelled":
        return SessionDecision("cancelled", "stop", "cancelled")
    if session.round_count >= session.limits.hard_cap:
        return SessionDecision("needs-human", "stop", "hard-cap")
    if session.open_p1_streak >= session.limits.stuck_p1_rounds:
        return SessionDecision("needs-human", "stop", "stuck-p1")
    if session.unverifiable_streak >= session.limits.unverifiable_rounds:
        return SessionDecision("needs-human", "stop", "unverifiable-rounds")
    if session.round_count >= session.limits.soft_gate:
        return SessionDecision("paused", "await-human", "soft-gate")
    return SessionDecision("running", "continue", "within-limits")


def append_round(
    state: Path,
    repo_id: str,
    session_id: str,
    *,
    open_p1: bool,
    unverifiable: bool,
    expected_head_sha: str | None = None,
    expected_branch: str | None = None,
) -> Session:
    with metadata_lock(state):
        session = load_session(state, repo_id, session_id)
        if session.state in ("cancelled", "needs-human", "failed", "completed"):
            raise ConfigError(f"session {session_id} is not accepting rounds ({session.state})")
        if expected_head_sha is not None and expected_head_sha != session.head_sha:
            raise ConfigError(f"session {session_id} is bound to another head")
        if expected_branch is not None and expected_branch != session.branch:
            raise ConfigError(f"session {session_id} is bound to another branch")
        updated = replace(
            session,
            round_count=session.round_count + 1,
            open_p1_streak=session.open_p1_streak + 1 if open_p1 else 0,
            unverifiable_streak=session.unverifiable_streak + 1 if unverifiable else 0,
            updated_at=utc_now(),
        )
        decision = evaluate_session(updated, None)
        updated = replace(updated, state=decision.state)
        directory = _session_dir(state, repo_id, session_id)
        sequence = _next_event_sequence(directory)
        _append_event(
            directory,
            SessionEvent(
                sequence,
                "round",
                updated.updated_at,
                decision.reason,
                updated.state,
                updated.round_count,
                updated.open_p1_streak,
                updated.unverifiable_streak,
                updated.cancel_requested,
            ),
        )
        _save_session(state, updated)
        return updated


def cancel_session(state: Path, repo_id: str, session_id: str) -> Session:
    with metadata_lock(state):
        session = load_session(state, repo_id, session_id)
        if session.state == "cancelled":
            return session
        updated = replace(session, state="cancelled", cancel_requested=True, updated_at=utc_now())
        directory = _session_dir(state, repo_id, session_id)
        _append_event(
            directory,
            SessionEvent(
                _next_event_sequence(directory),
                "cancel",
                updated.updated_at,
                "cancelled",
                "cancelled",
                updated.round_count,
                updated.open_p1_streak,
                updated.unverifiable_streak,
                True,
            ),
        )
        _save_session(state, updated)
        return updated


def resume_session(state: Path, repo_id: str, session_id: str) -> Session:
    with metadata_lock(state):
        session = load_session(state, repo_id, session_id)
        if session.state != "paused":
            raise ConfigError(f"session {session_id} is not paused")
        updated = replace(session, state="running", updated_at=utc_now())
        directory = _session_dir(state, repo_id, session_id)
        _append_event(
            directory,
            SessionEvent(
                _next_event_sequence(directory),
                "resume",
                updated.updated_at,
                "resumed",
                "running",
                updated.round_count,
                updated.open_p1_streak,
                updated.unverifiable_streak,
                False,
            ),
        )
        _save_session(state, updated)
        return updated


def _repo_state(args: argparse.Namespace) -> tuple[Path, RepoInfo]:
    info = resolve_repo(Path(args.repo) if args.repo else Path.cwd())
    return reject_inside_work_tree(state_dir(os.environ), info.root, "state directory"), info


def _session_output(value: object, as_json: bool) -> None:
    if as_json:
        if isinstance(value, Session):
            value = value.to_dict()
        elif isinstance(value, tuple):
            value = [item.to_dict() for item in value]
        print(json.dumps(value, indent=2, sort_keys=True))
    elif isinstance(value, Session):
        print(f"{value.session_id}  {value.state}  {value.branch}  rounds={value.round_count}")
    else:
        for item in value:
            print(f"{item.session_id}  {item.state}  {item.branch}  rounds={item.round_count}")


def add_sessions_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="sessions_command", required=True)
    start = sub.add_parser("start", help="start a bounded review session")
    start.add_argument("--repo", default=None)
    start.add_argument("--branch", required=True)
    start.add_argument("--head", default="HEAD")
    start.add_argument("--json", action="store_true")
    for name, help_text in (("list", "list review sessions"), ("show", "show a review session"), ("resume", "resume a paused session"), ("cancel", "cancel a review session")):
        item = sub.add_parser(name, help=help_text)
        item.add_argument("--repo", default=None)
        if name != "list":
            item.add_argument("--session", required=True)
        item.add_argument("--json", action="store_true")


def cmd_sessions(args: argparse.Namespace) -> int:
    try:
        state, info = _repo_state(args)
        if args.sessions_command == "start":
            head = (run_git(info.root, ["rev-parse", "--verify", f"{args.head}^{{commit}}"]) or "").strip()
            return _session_command_output(start_session(state, info, args.branch, head), args.json)
        if args.sessions_command == "list":
            _session_output(list_sessions(state, info.repo_id), args.json)
            return 0
        if args.sessions_command == "show":
            _session_output(load_session(state, info.repo_id, args.session), args.json)
            return 0
        if args.sessions_command == "cancel":
            return _session_command_output(cancel_session(state, info.repo_id, args.session), args.json)
        return _session_command_output(resume_session(state, info.repo_id, args.session), args.json)
    except (ConfigError, TrustError, PermissionError) as exc:
        print(f"sessions: {exc}", file=sys.stderr)
        raise


def _session_command_output(session: Session, as_json: bool) -> int:
    _session_output(session, as_json)
    return 0
