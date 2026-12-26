"""Pytest configuration shared across all test modules.

Sets ``BB_REST_DELAY=0`` so the REST crawler's inter-call polite delay (0.1s in
production) is eliminated in tests. This is the single biggest test-suite
accelerator: 21 crawl tests × ~4 REST calls × 0.1s = ~8s of pure sleep that
serves no purpose against fake fetchers.

The env var is set before any test module imports ``rest_crawler``, so the
module-level constant reads 0.0 at import time.

An autouse session fixture stubs ``url_policy._resolve_host_ips`` so the
public-URL DNS check (``is_resolved_public_https_url``) answers every hostname
with a public address instead of hitting the resolver: the suite must stay
offline and deterministic. Tests about that check override the stub locally.

An autouse session fixture guards ``socket.socket.connect`` and
``socket.socket.connect_ex`` so tests cannot open outbound non-loopback network
connections. Unix domain sockets (``AF_UNIX``) and loopback hosts
(``127.0.0.1``, ``localhost``, ``::1``) remain allowed for local test servers.
"""
from __future__ import annotations

import ipaddress
import os
import socket
from collections.abc import Iterator
from typing import Any

import pytest

os.environ.setdefault("BB_REST_DELAY", "0")

_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_AF_UNIX = getattr(socket, "AF_UNIX", None)

# A real, globally routable address (not a documentation range, which Python's
# ``ipaddress`` classifies as private) so stubbed names pass the public check.
_STUB_PUBLIC_IP = ipaddress.ip_address("93.184.216.34")


def _stub_resolve_host_ips(host: str, port: int) -> set[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Offline stand-in for ``socket.getaddrinfo``: every hostname is public."""
    return {_STUB_PUBLIC_IP}


def _check_allowed_socket_address(sock: socket.socket, address: Any) -> None:
    """Allow AF_UNIX and loopback destinations; block all other outbound hosts."""
    if _AF_UNIX is not None and sock.family == _AF_UNIX:
        return
    host = address[0] if isinstance(address, tuple) and address else None
    if isinstance(host, str) and host.lower() in _ALLOWED_LOOPBACK_HOSTS:
        return
    raise RuntimeError(
        f"Blocked non-loopback socket connection to {address!r} during offline tests"
    )


@pytest.fixture(autouse=True, scope="session")
def _offline_dns() -> Iterator[None]:
    """Keep the public-URL DNS check offline: no test resolves a real hostname."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("blackboard.url_policy._resolve_host_ips", _stub_resolve_host_ips)
        yield


@pytest.fixture(autouse=True, scope="session")
def _block_non_loopback_sockets() -> Iterator[None]:
    """Fail immediately if any test attempts a non-loopback socket connection."""
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex

    def guarded_connect(self: socket.socket, address: Any) -> None:
        _check_allowed_socket_address(self, address)
        return orig_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:
        _check_allowed_socket_address(self, address)
        return orig_connect_ex(self, address)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(socket.socket, "connect", guarded_connect)
        mp.setattr(socket.socket, "connect_ex", guarded_connect_ex)
        yield
