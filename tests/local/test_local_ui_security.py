"""Loopback dashboard security contract."""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote

import pytest


def _request(server, method="GET", path="/api/v1/health", headers=None, body=None):
    url = f"http://127.0.0.1:{server.server_port}{path}"
    request = urllib.request.Request(url, method=method, headers=headers or {}, data=body)
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


@pytest.fixture
def running_server(tmp_path):
    from loopkeeper.local.ui.security import LaunchSecrets
    from loopkeeper.local.ui.server import UiAddress, create_server

    secrets = LaunchSecrets(token="token-a", csrf="csrf-a")
    server = create_server(tmp_path / "state", UiAddress(), secrets)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, secrets
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_health_requires_loopback_host_and_launch_token(running_server):
    server, secrets = running_server
    status, headers, body = _request(
        server,
        headers={"Host": f"127.0.0.1:{server.server_port}", "X-Loopkeeper-Token": secrets.token},
    )
    assert status == 200
    assert json.loads(body)["status"] == "ok"
    assert headers["Cache-Control"] == "no-store"
    assert "Content-Security-Policy" in headers

    status, headers, body = _request(
        server,
        path="/",
        headers={"Host": f"127.0.0.1:{server.server_port}"},
    )
    assert status == 200 and headers["Content-Type"].startswith("text/html") and b"Loopkeeper dashboard" in body
    assert b"/app.js" in body

    status, _headers, body = _request(
        server,
        path="/app.js",
        headers={"Host": f"127.0.0.1:{server.server_port}"},
    )
    assert status == 200 and b"location.hash" in body and b"X-Loopkeeper-Token" in body

    status, headers, body = _request(
        server,
        path="/app.css",
        headers={"Host": f"127.0.0.1:{server.server_port}"},
    )
    assert status == 200 and headers["Content-Type"].startswith("text/css") and b".topbar" in body

    status, _headers, _body = _request(server, headers={"Host": f"127.0.0.1:{server.server_port}"})
    assert status == 403
    status, _headers, _body = _request(
        server,
        headers={"Host": f"localhost:{server.server_port}", "X-Loopkeeper-Token": secrets.token},
    )
    assert status == 403


def test_state_changing_requests_require_origin_and_csrf(running_server):
    server, secrets = running_server
    common = {
        "Host": f"127.0.0.1:{server.server_port}",
        "X-Loopkeeper-Token": secrets.token,
        "Content-Length": "0",
    }
    status, _headers, _body = _request(server, method="POST", path="/api/v1/setup/preview", headers=common)
    assert status == 403
    common.update({"Origin": f"http://127.0.0.1:{server.server_port}", "X-Loopkeeper-CSRF": secrets.csrf})
    status, _headers, _body = _request(server, method="POST", path="/api/v1/setup/preview", headers=common)
    assert status == 404


def test_setup_mutations_use_csrf_and_shared_plan_services(running_server, repo):
    from loopkeeper.local.registry import register, resolve_repo

    server, secrets = running_server
    info = resolve_repo(repo)
    register(server.state, info)
    headers = {
        "Host": f"127.0.0.1:{server.server_port}",
        "Origin": f"http://127.0.0.1:{server.server_port}",
        "X-Loopkeeper-Token": secrets.token,
        "X-Loopkeeper-CSRF": secrets.csrf,
        "Content-Type": "application/json",
    }
    body = b'{"hook":false}'
    status, _response_headers, preview_body = _request(
        server,
        method="POST",
        path=f"/api/v1/repos/{info.repo_id}/setup/preview",
        headers=headers,
        body=body,
    )
    assert status == 200
    preview = json.loads(preview_body)
    apply_body = json.dumps({"plan": preview["plan"], "plan_digest": "0" * 64}).encode("utf-8")
    status, _response_headers, response_body = _request(
        server,
        method="POST",
        path=f"/api/v1/repos/{info.repo_id}/setup/apply",
        headers=headers,
        body=apply_body,
    )
    assert status == 409
    assert json.loads(response_body)["error"] == "setup plan is stale; request a new preview"


def test_dashboard_arbitrate_action_is_async_and_pollable(running_server, repo):
    from loopkeeper.local.registry import register, resolve_repo

    server, secrets = running_server
    info = resolve_repo(repo)
    register(server.state, info)
    headers = {
        "Host": f"127.0.0.1:{server.server_port}",
        "Origin": f"http://127.0.0.1:{server.server_port}",
        "X-Loopkeeper-Token": secrets.token,
        "X-Loopkeeper-CSRF": secrets.csrf,
        "Content-Type": "application/json",
    }
    status, _response_headers, body = _request(
        server,
        method="POST",
        path=f"/api/v1/repos/{info.repo_id}/actions/arbitrate",
        headers=headers,
        body=b'{"branch":"feature"}',
    )
    assert status == 202
    job = json.loads(body)["job"]
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        status, _response_headers, body = _request(
            server,
            path=f"/api/v1/jobs/{job['job_id']}",
            headers={"Host": headers["Host"], "X-Loopkeeper-Token": secrets.token},
        )
        assert status == 200
        record = json.loads(body)
        if record["status"] == "failed":
            pytest.fail(record["error"])
        if record["status"] == "succeeded":
            assert record["result"]["decision"] is None
            break
        time.sleep(0.01)
    else:
        pytest.fail("dashboard job did not complete")


def test_browser_bootstrap_exchanges_fragment_token_for_csrf(running_server):
    server, secrets = running_server
    headers = {"Host": f"127.0.0.1:{server.server_port}", "X-Loopkeeper-Token": secrets.token}
    status, _headers, body = _request(server, path="/api/v1/bootstrap", headers=headers)
    assert status == 200
    assert json.loads(body)["csrf"] == secrets.csrf


def test_authorized_read_only_routes_use_dashboard_services(running_server, repo):
    from loopkeeper.local.registry import register, resolve_repo

    server, secrets = running_server
    info = resolve_repo(repo)
    register(server.state, info)
    headers = {
        "Host": f"127.0.0.1:{server.server_port}",
        "X-Loopkeeper-Token": secrets.token,
    }

    status, _response_headers, body = _request(server, path="/api/v1/workspace", headers=headers)
    assert status == 200
    assert json.loads(body)["repos"][0]["repo_id"] == info.repo_id

    status, _response_headers, body = _request(
        server,
        path=f"/api/v1/repos/{info.repo_id}/changes/{quote('feature', safe='')}",
        headers=headers,
    )
    assert status == 200
    assert json.loads(body)["assurance"]["freshness"] == "missing"

    status, _response_headers, _body = _request(
        server,
        path="/api/v1/workspace",
        headers={"Host": headers["Host"]},
    )
    assert status == 403


def test_origins_and_request_bodies_are_bounded(running_server):
    server, secrets = running_server
    headers = {
        "Host": f"127.0.0.1:{server.server_port}",
        "Origin": f"http://127.0.0.1:{server.server_port}",
        "X-Loopkeeper-Token": secrets.token,
        "X-Loopkeeper-CSRF": secrets.csrf,
        "Content-Length": str(2_000_001),
    }
    status, _headers, _body = _request(server, method="POST", path="/api/v1/setup/preview", headers=headers, body=b"x")
    assert status == 413

    headers["Origin"] = "http://evil.example"
    headers["Content-Length"] = "0"
    status, _headers, _body = _request(server, method="POST", path="/api/v1/setup/preview", headers=headers)
    assert status == 403


def test_incomplete_body_hits_an_absolute_deadline(running_server, monkeypatch):
    import loopkeeper.local.ui.server as server_module

    monkeypatch.setattr(server_module, "REQUEST_BODY_DEADLINE_SECONDS", 0.05)
    server, secrets = running_server
    sock = socket.create_connection(("127.0.0.1", server.server_port), timeout=2)
    try:
        request = (
            f"POST /api/v1/setup/preview HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{server.server_port}\r\n"
            f"Origin: http://127.0.0.1:{server.server_port}\r\n"
            f"X-Loopkeeper-Token: {secrets.token}\r\n"
            f"X-Loopkeeper-CSRF: {secrets.csrf}\r\n"
            "Content-Length: 10\r\n\r\n"
            "x"
        )
        sock.sendall(request.encode("ascii"))
        response = sock.recv(4096)
        assert b"408" in response
    finally:
        sock.close()


def test_incomplete_headers_hit_an_absolute_deadline(running_server, monkeypatch):
    import loopkeeper.local.ui.server as server_module

    monkeypatch.setattr(server_module, "REQUEST_HEADER_DEADLINE_SECONDS", 0.05)
    server, _secrets = running_server
    sock = socket.create_connection(("127.0.0.1", server.server_port), timeout=2)
    try:
        sock.sendall(f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{server.server_port}\r\n".encode("ascii"))
        response = sock.recv(4096)
        assert response == b"" or b"408" in response
    finally:
        sock.close()
