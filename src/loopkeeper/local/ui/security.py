"""Authentication and origin checks for the localhost dashboard."""

from __future__ import annotations

import secrets
from dataclasses import dataclass


@dataclass(frozen=True)
class LaunchSecrets:
    token: str
    csrf: str


def new_launch_secrets() -> LaunchSecrets:
    return LaunchSecrets(token=secrets.token_urlsafe(32), csrf=secrets.token_urlsafe(32))


def expected_host(port: int) -> str:
    return f"127.0.0.1:{port}"


def expected_origin(port: int) -> str:
    return f"http://127.0.0.1:{port}"
