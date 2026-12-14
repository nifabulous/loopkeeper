"""Stdlib localhost HTTP server with a per-launch trust boundary."""

from __future__ import annotations

import argparse
import hmac
import importlib.resources
import json
import os
import socket
import sys
import time
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .jobs import JobRunner
from .security import LaunchSecrets, expected_host, expected_origin, new_launch_secrets

MAX_BODY_BYTES = 2_000_000
REQUEST_HEADER_DEADLINE_SECONDS = 10.0
REQUEST_BODY_DEADLINE_SECONDS = 10.0
_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


@dataclass(frozen=True)
class UiAddress:
    host: str = "127.0.0.1"
    port: int = 0


class _DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, state: Path, launch: LaunchSecrets):
        super().__init__(address, handler)
        self.state = state
        self.launch = launch
        self.jobs = JobRunner(state)

    def server_close(self):
        self.jobs.shutdown(wait=True)
        super().server_close()

    def get_request(self):
        request, client_address = super().get_request()
        request.settimeout(REQUEST_HEADER_DEADLINE_SECONDS)
        return request, client_address


class _Handler(BaseHTTPRequestHandler):
    server: _DashboardServer

    def log_message(self, _format: str, *_args: object) -> None:
        # Tokens and repository data must never enter access logs.
        return

    def _json(self, status: int, value: object) -> None:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        for key, value in _SECURITY_HEADERS.items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _html(self, status: int, raw: bytes) -> None:
        self.send_response(status)
        for key, value in _SECURITY_HEADERS.items():
            self.send_header(key, value)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self, *, state_changing: bool) -> bool:
        if self.headers.get("Host") != expected_host(self.server.server_port):
            self._json(403, {"error": "invalid host"})
            return False
        token = self.headers.get("X-Loopkeeper-Token", "")
        if not hmac.compare_digest(token, self.server.launch.token):
            self._json(403, {"error": "invalid launch token"})
            return False
        if state_changing:
            if self.headers.get("Origin") != expected_origin(self.server.server_port):
                self._json(403, {"error": "invalid origin"})
                return False
            csrf = self.headers.get("X-Loopkeeper-CSRF", "")
            if not hmac.compare_digest(csrf, self.server.launch.csrf):
                self._json(403, {"error": "invalid csrf token"})
                return False
        return True

    def _read_body(self) -> bytes | None:
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length) if raw_length is not None else 0
        except ValueError:
            self._json(400, {"error": "invalid content length"})
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            self._json(413, {"error": "request body too large"})
            return None
        if length == 0:
            return b""
        deadline = time.monotonic() + REQUEST_BODY_DEADLINE_SECONDS
        original_timeout = self.connection.gettimeout()
        chunks = bytearray()
        try:
            while len(chunks) < length:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._json(408, {"error": "request body deadline exceeded"})
                    return None
                self.connection.settimeout(remaining)
                chunks.extend(self.rfile.read(min(64 * 1024, length - len(chunks))))
        except (TimeoutError, socket.timeout):
            self._json(408, {"error": "request body deadline exceeded"})
            return None
        finally:
            self.connection.settimeout(original_timeout)
        return bytes(chunks)

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        if self.headers.get("Host") != expected_host(self.server.server_port):
            self._json(403, {"error": "invalid host"})
            return
        if self.path in ("/", "/app.js", "/app.css", "/checks.js"):
            try:
                name = {"/": "index.html", "/app.js": "app.js", "/app.css": "app.css", "/checks.js": "checks.js"}[self.path]
                raw = importlib.resources.files("loopkeeper.resources.ui").joinpath(name).read_bytes()
            except (FileNotFoundError, ModuleNotFoundError):
                raw = b"" if self.path in ("/app.js", "/app.css") else b"<!doctype html><title>Loopkeeper</title><main>Loopkeeper dashboard</main>"
            if self.path in ("/app.js", "/checks.js"):
                self.send_response(200)
                for key, value in _SECURITY_HEADERS.items():
                    self.send_header(key, value)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif self.path == "/app.css":
                self.send_response(200)
                for key, value in _SECURITY_HEADERS.items():
                    self.send_header(key, value)
                self.send_header("Content-Type", "text/css; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                self._html(200, raw)
            return
        if not self._authorized(state_changing=False):
            return
        if self.path == "/api/v1/health":
            self._json(200, {"status": "ok"})
            return
        if self.path == "/api/v1/bootstrap":
            self._json(200, {"csrf": self.server.launch.csrf})
            return
        from .api import dispatch_get

        status, body = dispatch_get(self.server.state, self.path)
        self._json(status, body)

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        if not self._authorized(state_changing=True):
            return
        body = self._read_body()
        if body is None:
            return
        from .api import dispatch_post

        status, response = dispatch_post(self.server.state, self.path, body, job_runner=self.server.jobs)
        self._json(status, response)


def create_server(state: Path, address: UiAddress, launch: LaunchSecrets) -> ThreadingHTTPServer:
    if address.host != "127.0.0.1":
        raise ValueError("dashboard must bind to 127.0.0.1")
    return _DashboardServer((address.host, address.port), _Handler, state, launch)


def run_ui(state: Path, *, port: int = 0, open_browser: bool = True) -> int:
    launch = new_launch_secrets()
    server = create_server(state, UiAddress(port=port), launch)
    url = f"http://127.0.0.1:{server.server_port}/#{launch.token}"
    print(f"Loopkeeper dashboard: {url}", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


def add_ui_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--port", type=int, default=0, help="loopback port (default: choose an available port)")
    parser.add_argument("--no-open", action="store_true", help="do not open a browser window")


def cmd_ui(args: argparse.Namespace) -> int:
    try:
        from ..paths import state_dir

        return run_ui(state_dir(os.environ), port=args.port, open_browser=not args.no_open)
    except (ValueError, OSError) as exc:
        print(f"ui: {exc}", file=sys.stderr)
        raise
