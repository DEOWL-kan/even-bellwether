"""V2 Offline Test Harness: mechanically blocks ALL INET/INET6 sockets."""
from __future__ import annotations

import socket
import pytest

_ORIG_SOCKET = socket.socket


class BlockedSocket(_ORIG_SOCKET):
    def __init__(self, family=socket.AF_INET, type=socket.SOCK_STREAM, proto=0, fileno=None):
        if family in (socket.AF_INET, socket.AF_INET6):
            raise RuntimeError("V2 offline pytest mechanically forbids INET/INET6 sockets!")
        super().__init__(family, type, proto, fileno)


@pytest.fixture(autouse=True, scope="session")
def block_all_inet_sockets():
    socket.socket = BlockedSocket
    try:
        yield
    finally:
        socket.socket = _ORIG_SOCKET
