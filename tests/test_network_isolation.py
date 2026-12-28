"""Smoke tests for the session-scoped non-loopback socket guard in ``conftest.py``."""
from __future__ import annotations

import http.server
import os
import socket
import sys
import tempfile
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from http_fixture import local_http_server


class _OkHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.mark.parametrize(
    "family,address",
    [
        (socket.AF_INET, ("93.184.216.34", 443)),
        (socket.AF_INET, ("example.com", 443)),
        (socket.AF_INET, ("10.0.0.1", 80)),
        (socket.AF_INET6, ("2001:db8::1", 443, 0, 0)),
    ],
)
def test_external_connect_and_connect_ex_are_blocked(family: int, address: tuple) -> None:
    if family == socket.AF_INET6 and not socket.has_ipv6:
        pytest.skip("IPv6 not supported")
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        for call in (sock.connect, sock.connect_ex):
            with pytest.raises(RuntimeError, match="Blocked non-loopback socket connection"):
                call(address)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_loopback_http_server_succeeds(host: str) -> None:
    with local_http_server(_OkHandler) as server:
        with urllib.request.urlopen(f"http://{host}:{server.port}/health", timeout=5) as resp:
            assert resp.status == 200
            assert resp.read() == b"ok"


def test_loopback_connect_and_connect_ex_succeed() -> None:
    targets = [(socket.AF_INET, ("127.0.0.1", 0), ("127.0.0.1", "localhost", "LOCALHOST"))]
    if socket.has_ipv6:
        targets.append((socket.AF_INET6, ("::1", 0), ("::1",)))
    for family, bind_address, hosts in targets:
        with socket.socket(family, socket.SOCK_STREAM) as listener:
            try:
                listener.bind(bind_address)
            except OSError:
                pytest.skip("IPv6 loopback unavailable in this environment")
            listener.listen(2)
            port = listener.getsockname()[1]
            for host in hosts:
                with socket.socket(family, socket.SOCK_STREAM) as client:
                    client.connect((host, port, 0, 0) if family == socket.AF_INET6 else (host, port))
                    listener.accept()[0].close()
                with socket.socket(family, socket.SOCK_STREAM) as client:
                    address = (host, port, 0, 0) if family == socket.AF_INET6 else (host, port)
                    assert client.connect_ex(address) == 0
                    listener.accept()[0].close()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="AF_UNIX not available")
def test_unix_domain_socket_connect_and_connect_ex_succeed() -> None:
    # A short /tmp path stays below macOS's 104-byte sun_path limit.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="bb-sock-") as tmpdir:
        sock_path = os.path.join(tmpdir, "test.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(sock_path)
            listener.listen(2)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(sock_path)
                listener.accept()[0].close()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                assert client.connect_ex(sock_path) == 0
                listener.accept()[0].close()
