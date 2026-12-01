import socket
from unittest.mock import Mock

import pytest
from hh_applicant_tool.main import _SocksSMTPSSL


@pytest.mark.parametrize("timeout,expected", [(socket._GLOBAL_DEFAULT_TIMEOUT, 17), (8, 8), (None, None)])
def test_proxy_socket_accepts_smtp_timeout_values(monkeypatch, timeout, expected):
    sock = Mock()
    monkeypatch.setattr("hh_applicant_tool.main.socks.socksocket", lambda: sock)
    monkeypatch.setattr(socket, "getdefaulttimeout", lambda: 17)
    client = _SocksSMTPSSL(proxy={"host": "localhost", "port": 1080})
    client.context = Mock()
    client._get_socket("smtp.example.test", 465, timeout)
    sock.settimeout.assert_called_once_with(expected)
    sock.connect.assert_called_once_with(("smtp.example.test", 465))


def test_proxy_smtp_default_timeout_is_bounded():
    client = _SocksSMTPSSL(proxy={"host": "localhost", "port": 1080})
    assert client.timeout == 30
