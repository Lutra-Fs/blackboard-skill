"""Tests for the session-scoped non-loopback socket guard in conftest.py."""
from __future__ import annotations

import http.server
import os
import socket
import tempfile
import threading
import urllib.request

import pytest


class _OkHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.mark.parametrize(
    "address",
    [
        ("93.184.216.34", 443),
        ("example.com", 443),
        ("10.0.0.1", 80),
    ],
)
def test_external_ipv4_connect_is_blocked(address: tuple[str, int]) -> None:
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock,
        pytest.raises(RuntimeError, match="Blocked non-loopback socket connection"),
    ):
        sock.connect(address)


@pytest.mark.parametrize(
    "address",
    [
        ("93.184.216.34", 443),
        ("example.com", 443),
    ],
)
def test_external_ipv4_connect_ex_is_blocked(address: tuple[str, int]) -> None:
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock,
        pytest.raises(RuntimeError, match="Blocked non-loopback socket connection"),
    ):
        sock.connect_ex(address)


@pytest.mark.parametrize(
    "address",
    [
        ("2001:db8::1", 443),
        ("2001:db8::1", 443, 0, 0),
    ],
)
def test_external_ipv6_connect_and_connect_ex_are_blocked(
    address: tuple[object, ...],
) -> None:
    if not socket.has_ipv6:
        pytest.skip("IPv6 not supported")
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
        with pytest.raises(RuntimeError, match="Blocked non-loopback socket connection"):
            sock.connect(address)
        with pytest.raises(RuntimeError, match="Blocked non-loopback socket connection"):
            sock.connect_ex(address)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_loopback_threading_http_server_succeeds(host: str) -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=5) as resp:
            assert resp.status == 200
            assert resp.read() == b"ok"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "LOCALHOST"])
def test_loopback_connect_and_connect_ex_succeed(host: str) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(2)
        port = listener.getsockname()[1]

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            client.connect((host, port))
            accepted, _ = listener.accept()
            accepted.close()

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client_ex:
            rc = client_ex.connect_ex((host, port))
            assert rc == 0
            accepted, _ = listener.accept()
            accepted.close()


def test_ipv6_loopback_connect_and_connect_ex_succeed() -> None:
    if not socket.has_ipv6:
        pytest.skip("IPv6 not supported")
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as listener:
        try:
            listener.bind(("::1", 0))
        except OSError:
            pytest.skip("IPv6 loopback unavailable in this environment")
        listener.listen(2)
        port = listener.getsockname()[1]

        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as client:
            client.connect(("::1", port, 0, 0))
            accepted, _ = listener.accept()
            accepted.close()

        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as client_ex:
            rc = client_ex.connect_ex(("::1", port, 0, 0))
            assert rc == 0
            accepted, _ = listener.accept()
            accepted.close()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="AF_UNIX not available")
def test_unix_domain_socket_connect_and_connect_ex_succeed() -> None:
    # Use a short /tmp path to stay well below macOS's 104-byte sun_path limit.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="bb-sock-") as tmpdir:
        sock_path = os.path.join(tmpdir, "test.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(sock_path)
            listener.listen(2)

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(sock_path)
                accepted, _ = listener.accept()
                accepted.close()

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client_ex:
                rc = client_ex.connect_ex(sock_path)
                assert rc == 0
                accepted, _ = listener.accept()
                accepted.close()
