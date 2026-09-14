"""Offline by default; live APIs require the explicit ``network`` marker.

This lightweight socket guard catches accidental outbound connections without
interfering with TestClient, mocked transports, loopback or Unix sockets. It is
not an OS sandbox and does not constrain subprocesses or native networking.
"""

from __future__ import annotations

import ipaddress
from pathlib import Path
import socket
import tempfile

import pytest


# Configure before collection: service.app creates its app while imported.
def pytest_configure(config):
    from qatlas_search import config as settings_config

    cache = Path(config.rootpath) / ".pytest_cache"
    cache.mkdir(exist_ok=True)
    home = tempfile.TemporaryDirectory(prefix="test-home-", dir=cache)
    isolation = pytest.MonkeyPatch()
    isolation.setenv("HOME", home.name)
    isolation.setenv("XDG_CONFIG_HOME", home.name)
    isolation.setenv("NETRC", str(Path(home.name) / "no-netrc"))
    isolation.setattr(settings_config, "_config_paths", lambda: [])
    config._qatlas_isolation = (isolation, home)


def pytest_unconfigure(config):
    if isolation := getattr(config, "_qatlas_isolation", None):
        isolation[0].undo()
        isolation[1].cleanup()


def _check_local(host):
    if isinstance(host, bytes):
        host = host.decode("ascii")
    if host == "localhost":
        return
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    pytest.fail(f"Unexpected external network access to {host!r}; mock it or mark network")


@pytest.fixture(autouse=True)
def offline_network(request, monkeypatch):
    if request.node.get_closest_marker("network"):
        return
    getaddrinfo = socket.getaddrinfo
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex

    def local_getaddrinfo(host, port, *args, **kwargs):
        # None is a passive bind address, not an external DNS request.
        if host is not None:
            _check_local(host)
        return getaddrinfo(host, port, *args, **kwargs)

    def local_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            _check_local(address[0])
        return connect(sock, address)

    def local_connect_ex(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            _check_local(address[0])
        return connect_ex(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", local_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", local_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", local_connect_ex)
