"""Exercise the lightweight guard without contacting any external host."""

import os
from pathlib import Path
import socket

import httpx
import pytest

from qatlas_search.config import Settings, get_settings


@pytest.mark.parametrize("host", ["example.invalid", "203.0.113.1", "2001:db8::1"])
def test_external_dns_blocked_before_lookup(host):
    with pytest.raises(pytest.fail.Exception, match="Unexpected external network"):
        socket.getaddrinfo(host, 443)


@pytest.mark.parametrize("method", ["connect", "connect_ex"])
def test_external_direct_socket_blocked(method):
    with socket.socket() as sock:
        with pytest.raises(pytest.fail.Exception, match="Unexpected external network"):
            getattr(sock, method)(("203.0.113.1", 443))


def test_loopback_still_works():
    with socket.socket() as server, socket.socket() as client:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        client.settimeout(1)
        client.connect(server.getsockname())
        connection, _ = server.accept()
        connection.close()
    assert socket.getaddrinfo("localhost", 80)


def test_mock_transport_does_not_require_network_marker():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
    with httpx.Client(transport=transport) as client:
        assert client.get("https://example.invalid").json() == {"ok": True}


def test_personal_configuration_and_netrc_are_not_used():
    assert get_settings() == Settings()
    assert "test-home-" in str(Path.home())
    assert Path(os.environ["NETRC"]).parent == Path.home()
    assert not Path(os.environ["NETRC"]).exists()
